import json
import multiprocessing
import os
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from post_cli import PostingSession, reconcile, send
from post_state import PostState, match_post, media_files

PROFILE = {"name": "test", "expected_account": {"service": "example", "account_id": "alice"}}
NOW = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)


def try_reserve(directory, config, draft_id, results):
    try:
        PostState(directory, config).reserve(draft_id)
    except ValueError as exc:
        results.put(str(exc))
    else:
        results.put("reserved")


class PostingTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "rate.json"
        self.config.write_text(json.dumps({
            "defaults": {"post": {"hour": 1, "day": 2}, "reaction": {"hour": 5, "day": 12}},
            "consecutive_failures": 3, "reconcile_minutes": 10,
        }))
        self.current = NOW
        self.state = PostState(self.root / "state", self.config, lambda: self.current)

    def draft(self, body="alpha"):
        return self.state.draft(PROFILE, body, [])

    def test_append_and_duplicate(self):
        entry = self.draft(" alpha\n beta ")
        original = self.state.ledger.read_bytes()
        self.state.reserve(entry["id"])
        duplicate = self.draft("alpha beta")
        with self.assertRaisesRegex(ValueError, "unknown submission"):
            self.state.start("test", duplicate["id"])
        confirmed = self.state.transition(entry["id"], "confirmed", "fixture", status_id="1")
        self.assertTrue(self.state.ledger.read_bytes().startswith(original))
        self.assertEqual(self.state.entries("test")[0], confirmed)
        self.assertEqual([event["state"] for event in confirmed["history"]],
                         ["planned", "unknown", "confirmed"])

    def test_windows_count_unknown(self):
        self.state.reserve(self.draft()["id"])
        second = self.draft("beta")
        with self.assertRaisesRegex(ValueError, "hour"):
            self.state.reserve(second["id"])
        self.current += timedelta(hours=1)
        self.state.reserve(second["id"])
        self.current += timedelta(hours=1)
        third = self.draft("gamma")
        with self.assertRaisesRegex(ValueError, "day"):
            self.state.reserve(third["id"])
        self.current += timedelta(days=1)
        self.state.reserve(third["id"])

    def failure_count(self):
        path = self.state.directory / "failures.json"
        return json.loads(path.read_text()) if path.exists() else 0

    def test_local_day_boundary_and_future_reservations(self):
        previous_tz = os.environ.get("TZ")
        self.addCleanup(time.tzset)
        if previous_tz is None:
            self.addCleanup(os.environ.pop, "TZ", None)
        else:
            self.addCleanup(os.environ.__setitem__, "TZ", previous_tz)
        os.environ["TZ"] = "Asia/Tokyo"
        time.tzset()
        self.current = datetime(2026, 1, 2, 23, 59, tzinfo=ZoneInfo("Asia/Tokyo"))
        self.state.reserve(self.draft()["id"])
        self.current += timedelta(minutes=2)
        usage = self.state.limits("test")["operations"]["post"]
        self.assertEqual((usage["day"]["used"], usage["hour"]["used"]), (0, 1))
        self.current -= timedelta(minutes=3)
        self.assertEqual(self.state.limits("test")["operations"]["post"]["hour"]["used"], 1)

    def test_reconciled_confirmation_preserves_streak_and_send_confirmation_resets(self):
        first = self.state.reserve(self.draft()["id"])
        self.state.transition(first["id"], "unknown", "confirmation_pending", execution_failure=True)
        self.state.transition(first["id"], "confirmed", "reconciled", status_id="1")
        self.assertEqual(self.failure_count(), 1)
        self.current += timedelta(hours=1)
        second = self.state.reserve(self.draft("beta")["id"])
        self.state.transition(second["id"], "confirmed", "confirmed", status_id="2")
        self.assertEqual(self.failure_count(), 0)

    def test_parallel_reservations(self):
        context = multiprocessing.get_context("fork")
        results = context.Queue()
        drafts = [self.draft(str(index))["id"] for index in range(6)]
        processes = [context.Process(target=try_reserve,
                                     args=(self.state.directory, self.config, draft, results))
                     for draft in drafts]
        for process in processes:
            process.start()
        for process in processes:
            process.join(5)
            self.assertEqual(process.exitcode, 0)
        outcomes = [results.get(timeout=1) for _ in drafts]
        self.assertCountEqual(outcomes, ["reserved"] + ["Rate limit reached (hour)"] * 5)
        results.close()

    def test_failure_halt_resume_and_gate(self):
        for number in range(3):
            entry = self.state.reserve(self.draft(str(number))["id"])
            self.state.transition(entry["id"], "failed", "fixture", execution_failure=True)
            self.current += timedelta(days=1)
        pending = self.draft()["id"]
        with self.assertRaisesRegex(ValueError, "halted"):
            self.state.start("test", pending, dry_run=True)
        self.state.halt(False, "resume")
        self.assertEqual(self.failure_count(), 0)
        verify = Mock()
        with self.assertRaisesRegex(ValueError, "reserved"):
            with self.state.submit_gate(pending, verify):
                self.fail("Gate opened")
        self.state.reserve(pending)
        self.state.halt(True, "warning")
        with self.assertRaisesRegex(ValueError, "warning"):
            with self.state.submit_gate(pending, verify):
                self.fail("Gate opened")
        self.state.halt(False, "resume")
        verify.side_effect = ValueError("account changed")
        with self.assertRaisesRegex(ValueError, "account changed"):
            with self.state.submit_gate(pending, verify):
                self.fail("Gate opened")
        self.assertEqual(self.state.entries("test")[-1]["note"], "reserved")

    def test_media(self):
        with patch.dict(os.environ, TABCTL_POST_MEDIA=str(self.root)):
            (self.root / "image.png").touch()
            (self.root / "outside").symlink_to(self.root.parent, target_is_directory=True)
            self.assertEqual(media_files(["image.png"]), [self.root / "image.png"])
            for names in (["image.png"] * 5, ["../escape"], ["/absolute"], ["outside/file"]):
                with self.subTest(names=names), self.assertRaises(ValueError):
                    media_files(names)

    @contextmanager
    def browser(self, profile):
        yield self.page

    def setup_browser(self):
        self.page = Mock(url="https://example.test/home")
        self.targets = {key: Mock() for key in ("composer", "body", "close", "submit", "profile_link", "discard")}
        self.targets["profile_link"].first.get_attribute.return_value = "/alice"
        for target in self.targets.values():
            target.first.element_handle.return_value.evaluate.return_value = False
        self.targets["submit"].element_handles.return_value = [Mock()]
        body = self.targets["body"].first
        body.evaluate.return_value = ""
        body.fill.side_effect = lambda text: setattr(body.evaluate, "return_value", text)
        self.page.locator.side_effect = self.targets.__getitem__
        return {
            "account_check": {"js": "account function"},
            "post": {
                "home_url": self.page.url, "confirmation_wait_seconds": 0,
                "plugin": "example_post.py", "selectors": {key: key for key in self.targets},
            },
        }

    def test_dry_run_subprocess_never_clicks_submit(self):
        site = self.setup_browser()
        with patch("post_cli.posting_page", self.browser), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")
        ):
            result = send(self.state, PROFILE, site, self.draft(), True, "extract",
                          lambda evaluate: ("alice", "verified"), self.root)
        self.targets["submit"].first.click.assert_not_called()
        self.targets["close"].first.element_handle.return_value.click.assert_called_once()
        self.assertEqual((result["state"], result["note"]), ("planned", "dry_run"))
        self.assertEqual(self.state.limits("test")["operations"]["post"]["hour"]["used"], 0)

    def test_local_plugin_dry_run_discards(self):
        site = self.setup_browser()
        site["post"]["plugin"] = "example_post_full.py"
        self.targets["discard"].first.is_visible.return_value = True
        with patch("post_cli.posting_page", self.browser), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")
        ):
            result = send(self.state, PROFILE, site, self.draft(), True, "extract",
                          lambda evaluate: ("alice", "verified"), self.root)
        self.targets["submit"].first.click.assert_not_called()
        self.targets["discard"].first.element_handle.return_value.click.assert_called_once()
        self.assertEqual(result["note"], "dry_run")

    def test_reconcile_found_and_missing(self):
        site = self.setup_browser()
        good = {"id": "1", "url": "https://example.test/alice/item/1",
                "text": " alpha ", "time": NOW.isoformat(), "author": "@ALICE"}
        with patch("post_cli.posting_page", self.browser):
            for index, items in enumerate((
                [{**good, "author": "@bob"}, good],
                [{**good, "text": "beta", "time": (NOW - timedelta(hours=1)).isoformat()},
                 {**good, "text": "beta", "author": "@bob"}],
            )):
                self.current = NOW + timedelta(hours=index)
                entry = self.state.reserve(self.draft(("alpha", "beta")[index])["id"])
                self.page.evaluate.side_effect = lambda script: (
                    items if script == "extract" else [800, 600])
                result, = reconcile(self.state, PROFILE, site, [entry], "extract",
                                    lambda evaluate: ("alice", "verified"), self.root)
                self.assertEqual(result["state"], ("confirmed", "needs_human")[index])
                self.assertEqual(result["status_id"], ("1", None)[index])
        self.targets["submit"].first.click.assert_not_called()

    def test_dry_run_rejects_residual_input_and_keeps_planned(self):
        site = self.setup_browser()
        self.targets["body"].first.evaluate.return_value = "leftover"
        with patch("post_cli.posting_page", self.browser), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")
        ), self.assertRaisesRegex(RuntimeError, "already contains"):
            send(self.state, PROFILE, site, self.draft(), True, "extract",
                 lambda evaluate: ("alice", "verified"), self.root)
        entry, = self.state.entries("test")
        self.assertEqual((entry["state"], entry["note"]), ("planned", "dry_run_failed"))
        self.assertEqual(self.failure_count(), 0)
        self.targets["body"].first.fill.assert_not_called()

    def test_send_refuses_account_change_without_counting(self):
        site = self.setup_browser()
        account = Mock(side_effect=[("alice", "verified"), ("bob", "account changed")])
        with patch("post_cli.posting_page", self.browser), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")
        ), self.assertRaisesRegex(RuntimeError, "account changed"):
            send(self.state, PROFILE, site, self.draft(), False, "extract", account, self.root)
        self.targets["submit"].first.click.assert_not_called()
        entry, = self.state.entries("test")
        self.assertIsNotNone(entry["submitted_at"])
        self.assertEqual(entry["state"], "failed")
        self.assertEqual(self.failure_count(), 0)

    def test_send_navigation_refusal_does_not_count(self):
        site = self.setup_browser()
        account = Mock(side_effect=[("alice", "verified"), ("bob", "account changed")])

        def plugin(path, dispatch, job):
            dispatch("navigate", target="home")

        with patch("post_cli.posting_page", self.browser), patch("post_cli.run_plugin", plugin), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")
        ), self.assertRaisesRegex(RuntimeError, "account changed"):
            send(self.state, PROFILE, site, self.draft(), False, "extract", account, self.root)
        self.targets["submit"].first.click.assert_not_called()
        entry, = self.state.entries("test")
        self.assertIsNotNone(entry["submitted_at"])
        self.assertEqual(entry["state"], "failed")
        self.assertEqual(self.failure_count(), 0)

    def test_send_confirms_after_delayed_profile_update(self):
        site = self.setup_browser()
        site["post"]["confirmation_wait_seconds"] = 10
        other = {"id": "1", "text": "previous post", "author": "alice",
                 "time": (NOW - timedelta(minutes=3)).isoformat()}
        match = {"id": "2", "text": "alpha", "author": "alice",
                 "time": NOW.isoformat(), "url": "https://example.test/alice/item/2"}
        self.page.evaluate.side_effect = [[other], [other], [match, other]]
        self.state.config["reconcile_max_scrolls"] = 0
        with patch("post_cli.posting_page", self.browser), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")
        ):
            result = send(self.state, PROFILE, site, self.draft(), False, "extract",
                          lambda evaluate: ("alice", "verified"), self.root)
        self.targets["submit"].first.click.assert_called_once()
        self.assertEqual(self.page.wait_for_timeout.call_count, 2)
        self.assertEqual((result["state"], result["status_id"]), ("confirmed", "2"))

    def setup_media_browser(self):
        site = self.setup_browser()
        for key in ("media", "media_ready"):
            self.targets[key] = Mock()
            site["post"]["selectors"][key] = key
        self.targets["media_ready"].first.is_visible.return_value = False
        self.targets["media"].evaluate_all.return_value = False
        (self.root / "image.png").write_bytes(b"fixture")
        return site

    def test_media_only_send_needs_human_without_counting(self):
        site = self.setup_media_browser()
        with patch("post_cli.posting_page", self.browser), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local"), TABCTL_POST_MEDIA=str(self.root)
        ):
            draft = self.state.draft(PROFILE, " ", ["image.png"])
            result = send(self.state, PROFILE, site, draft, False, "extract",
                          lambda evaluate: ("alice", "verified"), self.root)
        self.targets["submit"].first.click.assert_called_once()
        self.page.evaluate.assert_not_called()
        self.assertEqual(result["state"], "needs_human")
        self.assertIn("Empty body", result["note"])
        self.assertEqual(self.failure_count(), 0)

    def test_media_only_send_counts_uncertain_click_failure(self):
        site = self.setup_media_browser()
        self.targets["submit"].first.click.side_effect = RuntimeError("click timed out")
        with patch("post_cli.posting_page", self.browser), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local"), TABCTL_POST_MEDIA=str(self.root)
        ), self.assertRaisesRegex(RuntimeError, "click timed out"):
            draft = self.state.draft(PROFILE, " ", ["image.png"])
            send(self.state, PROFILE, site, draft, False, "extract",
                 lambda evaluate: ("alice", "verified"), self.root)
        entry, = self.state.entries("test")
        self.assertEqual((entry["state"], entry["note"]), ("unknown", "confirmation_pending"))
        self.assertEqual(self.failure_count(), 1)

    def test_media_only_send_counts_plugin_failure_after_submit(self):
        site = self.setup_media_browser()

        def plugin(path, dispatch, job):
            dispatch("attach_file")
            dispatch("submit")
            raise RuntimeError("plugin failed after submit")

        with patch("post_cli.posting_page", self.browser), patch("post_cli.run_plugin", plugin), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local"), TABCTL_POST_MEDIA=str(self.root)
        ), self.assertRaisesRegex(RuntimeError, "plugin failed after submit"):
            draft = self.state.draft(PROFILE, " ", ["image.png"])
            send(self.state, PROFILE, site, draft, False, "extract",
                 lambda evaluate: ("alice", "verified"), self.root)
        self.targets["submit"].first.click.assert_called_once()
        entry, = self.state.entries("test")
        self.assertEqual((entry["state"], entry["note"]), ("unknown", "confirmation_pending"))
        self.assertEqual(self.failure_count(), 1)

    def test_send_keeps_unknown_after_unstructured_confirmation(self):
        site = self.setup_browser()
        self.state.config["reconcile_max_scrolls"] = 0
        self.page.evaluate.return_value = [{"text": "fallback"}]
        with patch("post_cli.posting_page", self.browser), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")
        ), self.assertRaisesRegex(RuntimeError, "no structured posts"):
            send(self.state, PROFILE, site, self.draft(), False, "extract",
                 lambda evaluate: ("alice", "verified"), self.root)
        self.targets["submit"].first.click.assert_called_once()
        entry, = self.state.entries("test")
        self.assertEqual((entry["state"], entry["note"]), ("unknown", "confirmation_pending"))
        self.assertEqual(self.failure_count(), 0)

    def test_send_counts_uncertain_click_failure(self):
        site = self.setup_browser()
        self.targets["submit"].first.click.side_effect = RuntimeError("click timed out")
        with patch("post_cli.posting_page", self.browser), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")
        ), self.assertRaisesRegex(RuntimeError, "click timed out"):
            send(self.state, PROFILE, site, self.draft(), False, "extract",
                 lambda evaluate: ("alice", "verified"), self.root)
        entry, = self.state.entries("test")
        self.assertEqual((entry["state"], entry["note"]), ("unknown", "confirmation_pending"))
        self.assertEqual(self.failure_count(), 1)

    def test_composer_guards_and_unknown_signal(self):
        site = self.setup_browser()
        self.targets["media_ready"] = Mock()
        site["post"]["selectors"]["media_ready"] = "media_ready"
        self.targets["media_ready"].first.is_visible.return_value = True
        session = PostingSession(self.state, self.page, site, self.draft(), [], True,
                                 "extract", lambda evaluate: ("alice", "verified"), self.root)
        with self.assertRaisesRegex(ValueError, "already contains"):
            session.dispatch("fill")
        self.targets["body"].first.fill.assert_not_called()
        self.targets["body"].first.evaluate.return_value = "changed text"
        with self.assertRaisesRegex(ValueError, "differs"):
            session.dispatch("submit")
        self.targets["submit"].first.click.assert_not_called()
        composer = self.targets["composer"].first.element_handle.return_value
        submits = [Mock(), Mock()]
        self.targets["submit"].element_handles.return_value = submits
        composer.evaluate.side_effect = [False, True]
        with self.assertRaisesRegex(ValueError, "overlaps"):
            session.dispatch("click", target="composer")
        composer.click.assert_not_called()
        self.assertEqual(composer.evaluate.call_count, 2)
        with self.assertRaisesRegex(ValueError, "Unknown plugin signal"):
            session.dispatch("signal", reason="unexpected")
        self.assertTrue(self.state.limits("test")["halted"])

    def test_reconcile_scrolls_past_duplicate_and_fallback_stays_unknown(self):
        site = self.setup_browser()
        site["post"]["confirmation_wait_seconds"] = 10
        entry = self.state.reserve(self.draft()["id"])
        item = {"id": "1", "url": "https://example.test/alice/item/1",
                "text": "alpha", "time": NOW.isoformat(), "author": "alice"}
        batches = iter([[{"text": "fallback"}]] * 4)
        self.page.evaluate.side_effect = lambda script: (
            next(batches) if script == "extract" else [800, 600])
        with patch("post_cli.posting_page", self.browser):
            with self.assertRaisesRegex(ValueError, "no structured posts"):
                reconcile(self.state, PROFILE, site, [entry], "extract",
                          lambda evaluate: ("alice", "verified"), self.root)
            self.assertEqual(self.state.entries("test"), [entry])
            self.assertEqual(self.failure_count(), 0)
            self.assertEqual(self.page.mouse.wheel.call_count, 3)
            self.assertEqual(self.page.wait_for_timeout.call_count, 3)
            self.page.mouse.wheel.reset_mock()
            newer = {**item, "id": "2", "text": "different"}
            older = {**item, "id": "3", "time": (NOW - timedelta(minutes=3)).isoformat()}
            repost = {**older, "author": "bob", "author_matches": True,
                      "url": "https://example.test/bob/item/3"}
            excluded_author = {**older, "id": "4", "author_matches": False}
            batches = iter([[newer, repost], [newer, excluded_author], [item]])
            result, = reconcile(self.state, PROFILE, site, [entry], "extract",
                                lambda evaluate: ("alice", "verified"), self.root)
            self.assertEqual(result["status_id"], "1")
            self.assertEqual(self.page.mouse.wheel.call_count, 2)

    def test_match_window_claimed_id_and_media_only(self):
        entry = self.state.reserve(self.draft()["id"])
        item = {"id": "1", "url": "https://example.test/alice/item/1",
                "text": "alpha", "author": "alice"}
        for offset, matches in ((-3, False), (-2, True), (10, True), (11, False)):
            with self.subTest(offset=offset):
                item["time"] = (NOW + timedelta(minutes=offset)).isoformat()
                self.assertEqual(bool(match_post(entry, [item], 10)), matches)
        item["time"] = NOW.isoformat()
        self.state.transition(entry["id"], "confirmed", "reconciled", status_id="1")
        self.current += timedelta(hours=1)
        second = self.state.reserve(self.draft()["id"])
        item["time"] = self.current.isoformat()
        self.assertIsNone(match_post(second, [item], 10, self.state.confirmed_status_ids(second["id"])))
        with self.assertRaisesRegex(ValueError, "already confirmed"):
            self.state.transition(second["id"], "confirmed", "reconciled", status_id="1")
        self.assertIsNone(match_post({**second, "body": " "}, [{**item, "text": ""}], 10))


if __name__ == "__main__":
    unittest.main()
