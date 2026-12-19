import argparse
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import supervisor
from browser_profiles import expected_account_for, expected_accounts, load_browser_profiles
from post_cli import IgPostSession, PostingSession, add_igpost_parser, run_post
from post_state import PostState
from posting_session import ProfileExtractionError

PRIMARY = {"service": "example", "account_id": "alice"}
PHOTO = {"service": "example-photo", "account_id": "bob"}
PROFILE = {"name": "main", "user_data_dir": "/home/op/.browser-profile", "cdp_port": 9222,
           "expected_account": PRIMARY, "expected_accounts": [PRIMARY, PHOTO]}
SITE = json.loads((ROOT / "local/site_profiles.example.json").read_text())["profiles"][1]
HOME = SITE["igpost"]["home_url"]
NOW = "2026-01-01T12:00:00+00:00"
GRID = [{"code": code, "url": HOME + f"Bob/p/{code}/"} for code in ("old", "new")]


class IgPostTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "photo.jpg").write_bytes(b"photo")
        env = patch.dict(os.environ, TABCTL_POST_MEDIA=str(self.root),
                         TABCTL_STATE_DIR=str(self.root / "state"),
                         TABCTL_PLUGIN_DIR=str(ROOT / "local"),
                         TABCTL_RATE_CONFIG=str(ROOT / "config/rate_limits.json"))
        env.start()
        self.addCleanup(env.stop)
        self.state = PostState()

    def test_registry(self):
        def load(profile):
            path = self.root / "profiles.json"
            path.write_text(json.dumps({"profiles": [profile]}))
            return load_browser_profiles(path)[0]

        self.assertEqual(load(PROFILE), PROFILE)
        self.assertEqual(expected_accounts(PROFILE), [PRIMARY, PHOTO])
        self.assertEqual(expected_account_for(PROFILE, PHOTO["service"]), PHOTO)
        legacy = PROFILE.copy()
        del legacy["expected_accounts"]
        self.assertEqual(load(legacy), legacy)
        self.assertEqual(expected_accounts(legacy), [PRIMARY])
        self.assertIsNone(expected_account_for(legacy, PHOTO["service"]))
        self.assertEqual(expected_accounts({"expected_account": None}), [])
        for changes in ({"expected_accounts": [PHOTO]}, {"unknown": True},
                        {"expected_accounts": [PRIMARY, dict(PRIMARY, account_id="other")]},
                        {"expected_accounts": None}, {"expected_accounts": [PRIMARY, {}]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                load(dict(PROFILE, **changes))

    def cli(self, *args):
        parser = argparse.ArgumentParser()
        add_igpost_parser(parser.add_subparsers(dest="command"))
        with redirect_stdout(io.StringIO()):
            return run_post(parser.parse_args(["igpost", *args]), PROFILE, lambda: [SITE],
                            None, lambda evaluate: ("bob", None), self.root)

    def test_draft_and_independent_limits(self):
        with self.assertRaisesRegex(ValueError, "media"):
            self.cli("draft", "--text", "caption")
        self.cli("draft", "--text", "caption", "--media", "photo.jpg")
        entry, = self.state.entries("main")
        self.assertEqual((entry["operation"], entry["state"]), ("igpost", "planned"))
        self.assertEqual({key: entry[key] for key in PHOTO}, PHOTO)
        for operation in ("igpost", "post"):
            self.state.config["defaults"][operation]["hour"] = 1
        self.state.reserve(entry["id"])
        self.state.reserve(self.state.draft(PROFILE, "other", [])["id"])
        usage = self.state.limits("main")["operations"]
        for operation in ("igpost", "post"):
            self.assertEqual(usage[operation]["hour"], {"used": 1, "limit": 1})
        for bad in ([], {}, dict(PHOTO, service=" "), dict(PHOTO, account_id=1)):
            with self.assertRaises(ValueError):
                self.state.draft(PROFILE, "caption", [], operation="igpost", account=bad)

    def test_sample_plugin_dry_run(self):
        self.cli("draft", "--text", "caption", "--media", "photo.jpg")
        entry, = self.state.entries("main")
        with patch("post_cli.posting_page") as browser:
            page = browser.return_value.__enter__.return_value
            page.url = HOME
            control = page.locator.return_value.first
            control.inner_text.return_value = ""
            control.is_visible.side_effect = [False, False, True]
            control.evaluate.side_effect = ["", "caption"]
            self.assertEqual(self.cli("send", entry["id"], "--dry-run"), 0)
            control.set_input_files.assert_called_once()
            control.fill.assert_called_once_with("caption")
            control.click.assert_not_called()
            control.wait_for.assert_called_with(state="hidden")
        self.assertEqual(self.state.entries("main")[0]["state"], "planned")

    def session(self, cls=IgPostSession, body="caption"):
        page = Mock(url=HOME)
        page.locator.return_value.element_handles.return_value = []
        page.goto.side_effect = lambda url, **kwargs: setattr(page, "url", url)
        entry = self.state.draft(PROFILE, body, ["photo.jpg"], operation="igpost", account=PHOTO)
        entry["submitted_at"] = NOW
        return cls(self.state, page, SITE, entry, [], False, None, lambda fn: ("bob", None),
                   self.root, config=dict(SITE["igpost"], confirmation_wait_seconds=0))

    def test_snapshot_and_confirmation(self):
        for body in ("caption", ""):
            session = self.session(body=body)
            session.page.evaluate.side_effect = [GRID[:1], GRID[:1], GRID,
                                                 {"time": NOW, "text": "bob caption more"}]
            session.open_home()
            self.assertEqual(session._pre_codes, {"old"})
            session.reached = True
            self.assertEqual(session.dispatch("extract_profile"),
                             {"status_id": "new", "status_url": GRID[1]["url"]})

    def test_redirected_post(self):
        for path in ("other/p/new/", "Bob/p/other/"):
            session = self.session()
            session.page.goto.side_effect = lambda url, **kwargs: setattr(
                session.page, "url", HOME + path if url == GRID[1]["url"] else url)
            session.page.evaluate.side_effect = [GRID[1:], {"time": NOW, "text": "caption"}]
            self.assertIsNone(session.extract_profile())

    def test_captionless_requires_snapshot(self):
        session = self.session(body="  ")
        for snapshot in (None, set()):
            session._pre_codes = snapshot
            session.page.evaluate.side_effect = [GRID[1:], {"time": NOW, "text": ""}]
            match = session.extract_profile()
            if snapshot is None:
                self.assertIsNone(match)
            else:
                self.assertEqual(match["status_id"], "new")

    def test_captionless_reconcile_skips_grid(self):
        session = self.session(body="")
        self.assertIsNone(session._pre_codes)
        session.page.evaluate.side_effect = AssertionError("Unexpected grid evaluation")
        self.assertIsNone(session.extract_profile())
        session.page.evaluate.assert_not_called()

    def test_off_origin_candidate_skipped(self):
        session = self.session()
        other = {"code": "ZZZ", "url": "https://other.example/Bob/p/ZZZ/"}
        session.page.evaluate.side_effect = [[other, GRID[1]], {"time": NOW, "text": "caption"}]
        self.assertEqual(session.extract_profile()["status_id"], "new")

    def test_second_candidate_matches(self):
        session = self.session()
        session.page.evaluate.side_effect = [GRID, {"time": NOW, "text": "other"},
                                             {"time": NOW, "text": "caption"}]
        self.assertEqual(session.extract_profile()["status_id"], "new")

    def test_snapshot_waits_and_combines_reads(self):
        session = self.session()
        session.page.evaluate.side_effect = [[], GRID[:1], GRID[1:]]
        session.open_home()
        session.page.wait_for_timeout.assert_called_once_with(500)
        self.assertEqual(session._pre_codes, {"old", "new"})

    def test_close_resets_attachment(self):
        session = self.session()
        session._attached = True
        session.dispatch("click", target="close")
        self.assertFalse(session._attached)

    def test_status_ids_scoped_by_service(self):
        for first, second in (("instagram", "x"), ("x", "instagram")):
            with patch.dict(os.environ, TABCTL_STATE_DIR=str(self.root / first)):
                state = PostState()
                for i, service in enumerate((first, second, first)):
                    operation = "igpost" if service == "instagram" else "post"
                    entry = state.draft(PROFILE, "caption", [], operation=operation,
                                        account=dict(PHOTO, service=service))
                    state.reserve(entry["id"])
                    self.assertEqual(state.confirmed_status_ids(entry["id"]),
                                     {"12345"} if i == 2 else set())
                    if i == 2:
                        with self.assertRaisesRegex(ValueError, "already confirmed"):
                            state.transition(entry["id"], "confirmed", "confirmed", status_id="12345")
                    else:
                        state.transition(entry["id"], "confirmed", "confirmed", status_id="12345")

    def test_nonmatching_and_missing_posts(self):
        for stamp, text in (("2026-01-01T13:00:00+00:00", "caption"),
                            (None, "caption"), ("invalid", "caption"), (NOW, "other")):
            session = self.session()
            session.page.evaluate.side_effect = [GRID[:1], {"time": stamp, "text": text}]
            self.assertIsNone(session.extract_profile())
        session = self.session()
        session.reached = True
        session.page.evaluate.return_value = []
        with self.assertRaises(ProfileExtractionError):
            session.dispatch("extract_profile")
        self.assertTrue(session.extraction_failed)

    def test_next_only_for_photo_editor(self):
        session = self.session()
        session.dispatch("click", target="next")
        session.locator("next").element_handle.return_value.click.assert_called_once()
        with self.assertRaises(ValueError):
            self.session(PostingSession).dispatch("click", target="next")

    def test_browser_flags(self):
        with patch.object(supervisor, "validate_user_data_dir", return_value=self.root), \
                patch.object(supervisor.subprocess, "Popen") as popen:
            supervisor.start_browser(PROFILE)
        for flag in ("--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-webgpu"):
            self.assertIn(flag, popen.call_args.args[0])
