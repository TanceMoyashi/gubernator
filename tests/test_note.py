import argparse
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from note_cli import _config, add_note_parser, reconcile_note, run_note, send_note
from note_session import NoteSession
from post_state import PostState

PROFILE = {"name": "test", "expected_account": {"service": "note", "account_id": "alice"}}
EDIT = "https://note.com/notes/key-1/edit"


# ============================================================
# § 台帳と CLI
# ============================================================
class NoteTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = PostState(self.root, ROOT / "config/rate_limits.json")

    def draft(self, body="本文"):
        return self.state.draft(PROFILE, body, [], operation="note", title="題名")

    def test_title_and_validation(self):
        self.assertEqual(self.draft()["title"], "題名")
        for title in (None, "", "  ", 1):
            with self.subTest(title=title), self.assertRaisesRegex(ValueError, "title"):
                self.state.draft(PROFILE, "x", [], operation="note", title=title)
        with self.assertRaisesRegex(ValueError, "media"):
            self.state.draft(PROFILE, "x", ["file"], operation="note", title="T")
        with self.assertRaisesRegex(ValueError, "reply target"):
            self.state.draft(PROFILE, "x", [], operation="note", title="T", reply_to={})
        with self.assertRaisesRegex(ValueError, "title"):
            self.state.draft(PROFILE, "x", [], title="T")
        with self.assertRaisesRegex(ValueError, "title"):
            self.state.draft(PROFILE, "x", [], operation="reply", title="T",
                             reply_to={"id": "1", "author": "bob", "url": "url"})
        self.assertNotIn("title", self.state.draft(PROFILE, "x", []))

    def test_rate_and_duplicate(self):
        self.state.reserve(self.draft()["id"])
        with self.assertRaisesRegex(ValueError, "unknown submission"):
            self.state.start("test", self.draft()["id"])
        self.state.reserve(self.draft("two")["id"])
        with self.assertRaisesRegex(ValueError, "hour"):
            self.state.reserve(self.draft("three")["id"])
        self.state.reserve(self.state.draft(PROFILE, "post", [])["id"])
        usage = self.state.limits("test")["operations"]
        self.assertEqual(usage["note"]["hour"]["used"], 2)
        self.assertEqual(usage["post"]["hour"]["used"], 1)

    def test_body_file(self):
        parser = argparse.ArgumentParser()
        add_note_parser(parser.add_subparsers())
        path = self.root / "article.md"
        args = parser.parse_args(["note", "draft", "--title", "題名", "--body-file", str(path)])
        body = "# heading\r\n\r\n  本文  \r\n"
        with patch("note_cli.PostState", return_value=self.state), redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(FileNotFoundError):
                run_note(args, PROFILE, None, None, self.root)
            path.write_bytes(body.encode())
            run_note(args, PROFILE, None, None, self.root)
        entry, = self.state.entries("test")
        self.assertEqual(entry["id"], out.getvalue().strip())
        self.assertEqual(entry["body"], body)
        self.assertEqual(entry["title"], "題名")


# ============================================================
# § モックエディタとプラグイン RPC
# ============================================================
class NoteBrowserTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = PostState(self.root, ROOT / "config/rate_limits.json")
        self.entry = self.state.draft(PROFILE, "one\nline\n\ntwo", [], operation="note", title="A B")
        self.site = next(site for site in json.loads(
            (ROOT / "local/site_profiles.example.json").read_text())["profiles"] if "note" in site)
        config = self.site["note"]
        config["confirmation_wait_seconds"] = 0
        self.page = Mock(url=config["home_url"])
        targets = {selector: Mock() for selector in config["selectors"].values()}
        self.page.locator.side_effect = targets.__getitem__
        self.controls = {key: targets[value].first for key, value in config["selectors"].items()}
        for control in self.controls.values():
            control.element_handle.return_value.evaluate.return_value = False
        self.submit_locator = targets[config["selectors"]["submit"]]
        self.submit_locator.element_handles.return_value = []
        self.submit = self.controls["submit"]
        self.title = self.controls["title"]
        self.body = self.controls["body"]
        self.title.evaluate.return_value = "A  B"
        self.body.evaluate.return_value = "one line two"
        self.wait = Mock(return_value=("alice", None))
        self.session = NoteSession(self.state, self.page, self.site, self.entry, [], False,
                                   None, self.wait, self.root, config=config)

    def test_fill(self):
        for method in ("fill_title", "fill"):
            with self.assertRaises(ValueError):
                self.session.dispatch(method)
        self.title.evaluate.return_value = self.body.evaluate.return_value = ""
        self.session.dispatch("fill_title")
        self.title.fill.assert_called_once_with("A B")
        self.entry["body"] = "\r\n\r\none\r\nline\r\n\r\ntwo\r\n\r\n"
        self.session.dispatch("fill")
        self.body.element_handle.return_value.click.assert_called_once_with()
        self.assertEqual(self.page.keyboard.method_calls, [
            call.insert_text("one\nline"), call.press("Enter"), call.insert_text("two")])
        self.session.reached = True
        for method in ("fill_title", "fill"):
            with self.assertRaises(ValueError):
                self.session.dispatch(method)

    def test_composition(self):
        self.session.verify_composition()
        self.wait.assert_called_once()
        for control in (self.title, self.body):
            with patch.object(control.evaluate, "return_value", "different"):
                with self.assertRaises(ValueError):
                    self.session.verify_composition()

    def test_restricted_primitives(self):
        for method in ("navigate", "extract_profile", "extract_draft", "attach_file"):
            with self.assertRaises(ValueError):
                self.session.dispatch(method)
        self.session.dry_run = self.session.reached = True
        with self.assertRaises(ValueError):
            self.session.dispatch("extract_draft")

    def test_poll_and_confirm(self):
        self.session.reached = True
        self.session.config["confirmation_wait_seconds"] = 1
        self.page.wait_for_timeout.side_effect = lambda ms: setattr(self.page, "url", EDIT)
        self.assertEqual(self.session.dispatch("extract_draft"),
                         {"status_id": "key-1", "status_url": EDIT})
        self.page.wait_for_timeout.assert_called_once()

    def test_timeout_and_empty_body(self):
        self.session.reached = True
        with self.assertRaises(RuntimeError):
            self.session.dispatch("extract_draft")
        self.assertFalse(self.session.extraction_failed)
        self.entry["body"] = " "
        self.assertIsNone(self.session.dispatch("extract_draft"))

    def test_body_overlaps_submit(self):
        self.body.evaluate.return_value = ""
        element = self.body.element_handle.return_value
        element.evaluate.return_value = True
        self.submit_locator.element_handles.return_value = [Mock()]
        with self.assertRaisesRegex(ValueError, "overlaps"):
            self.session.dispatch("fill")
        element.click.assert_not_called()

    def test_confirmed_key_is_excluded(self):
        self.session.reached = True
        self.page.url = EDIT
        with patch.object(self.state, "confirmed_status_ids", return_value={"key-1"}) as ids:
            with self.assertRaisesRegex(ValueError, "already confirmed"):
                self.session.extract_draft()
            self.assertIsNone(self.session.match)
            self.assertEqual(self.session.draft_ref, {"status_id": "key-1", "status_url": EDIT})
            self.assertIsNone(self.session.extract_draft_at(EDIT))
            self.assertEqual(ids.call_args_list, [call(self.entry["id"])] * 2)

    def test_reconcile_retries_title_read_error(self):
        self.page.url = EDIT
        self.session.config["confirmation_wait_seconds"] = 1
        self.title.evaluate.side_effect = [TimeoutError(), "A B"]
        self.assertEqual(self.session.extract_draft_at(EDIT)["status_id"], "key-1")
        self.page.wait_for_timeout.assert_called_once()

    def test_missing_title_is_a_mismatch(self):
        self.page.url = EDIT
        self.title.evaluate.side_effect = TimeoutError()
        self.assertIsNone(self.session.extract_draft_at(EDIT))
        self.session.reached = True
        with self.assertRaisesRegex(ValueError, "Saved title differs"):
            self.session.extract_draft()

    def test_null_title_is_empty(self):
        self.title.evaluate.return_value = None
        self.assertEqual(self.session.title_text(), "")
        self.assertFalse(self.session._title_matches())

    def test_confirmation_wait_validation(self):
        for value in (None, "1", True, -0.1, float("nan"), float("inf")):
            with self.subTest(value=value), patch.dict(self.session.config, confirmation_wait_seconds=value):
                with self.assertRaisesRegex(ValueError, "confirmation_wait_seconds"):
                    _config(self.site)
        self.session.config["confirmation_wait_seconds"] = 0.5
        self.assertIs(_config(self.site), self.session.config)

    def test_invalid_selector_values(self):
        for key in ("title", "extra"):
            for value in ("", "  ", 1, None):
                with self.subTest(key=key, value=value), patch.dict(self.session.config["selectors"], {key: value}):
                    with self.assertRaisesRegex(ValueError, "selectors"):
                        _config(self.site)

    def test_invalid_config(self):
        for field, values in [
            ("draft_url_pattern", [None, "(", "/notes/key/edit"]),
            ("edit_url_template", [None, EDIT, EDIT + "/{id}/{unknown}", EDIT + "/{{id}}",
                                   "https://other.example/notes/{id}/edit"]),
        ]:
            for value in values:
                with self.subTest(field=field, value=value), patch.dict(self.session.config):
                    if value is None:
                        del self.session.config[field]
                    else:
                        self.session.config[field] = value
                    with self.assertRaises(ValueError):
                        _config(self.site)

    def test_invalid_config_records_dry_run_failure(self):
        del self.session.config["draft_url_pattern"]
        with self.assertRaisesRegex(RuntimeError, "draft_url_pattern"):
            self.send(True)
        entry, = self.state.entries("test")
        self.assertEqual(entry["note"], "dry_run_failed")

    def test_key_only_from_path(self):
        for suffix in ("?next=/notes/key-1/edit", "#/notes/key-1/edit"):
            self.assertIsNone(self.session._key(self.page.url + suffix))
        self.assertEqual(self.session._key(EDIT + "?next=/notes/other/edit"), "key-1")

    def test_reconcile_waits_for_key_and_title(self):
        self.session.config.pop("confirmation_wait_seconds")
        self.page.wait_for_timeout.side_effect = lambda ms: setattr(self.page, "url", EDIT)
        self.title.evaluate.side_effect = ["loading", "A B"]
        self.assertEqual(self.session.extract_draft_at(EDIT)["status_id"], "key-1")
        self.assertEqual(self.page.wait_for_timeout.call_count, 2)

    def test_reconcile_unstable_key_times_out(self):
        self.page.url = EDIT
        def change_url(script):
            self.page.url = EDIT.replace("key-1", "other")
            return "A B"

        self.title.evaluate.side_effect = change_url
        self.assertIsNone(self.session.extract_draft_at(EDIT))

    def test_mismatch_keeps_reference(self):
        self.page.url = EDIT
        self.session.reached = True
        self.title.evaluate.return_value = "other"
        with self.assertRaises(ValueError):
            self.session.dispatch("extract_draft")
        self.assertIsNone(self.session.match)
        self.assertEqual(self.session.draft_ref, {"status_id": "key-1", "status_url": EDIT})

    def send(self, dry_run):
        self.title.evaluate.return_value = self.body.evaluate.return_value = ""
        self.title.fill.side_effect = lambda text: setattr(self.title.evaluate, "return_value", text)
        self.page.keyboard.insert_text.side_effect = lambda text: setattr(
            self.body.evaluate, "return_value", self.body.evaluate.return_value + " " + text)
        with patch.dict(os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")), \
                patch("note_cli.posting_page", return_value=nullcontext(self.page)):
            return send_note(self.state, PROFILE, self.site, self.entry, dry_run, self.wait, self.root)

    def test_plugin_dry_run(self):
        self.controls["discard"].is_visible.return_value = True
        self.controls["discard"].inner_text.return_value = "破棄"
        result = self.send(True)
        self.assertEqual(result["state"], "planned")
        self.assertEqual(result["note"], "dry_run")
        self.submit.click.assert_not_called()
        for key in ("close", "discard"):
            self.controls[key].element_handle.return_value.click.assert_called_once()
        self.body.wait_for.assert_called_once_with(state="hidden")

    def test_plugin_save(self):
        self.submit.click.side_effect = lambda: setattr(self.page, "url", EDIT)
        self.assertEqual(self.send(False)["state"], "confirmed")
        self.submit.click.assert_called_once()

    def test_unknown_then_reconcile(self):
        def save():
            self.page.url = EDIT
            self.title.evaluate.return_value = "wrong"

        self.submit.click.side_effect = save
        with self.assertRaises(RuntimeError):
            self.send(False)
        entry, = self.state.entries("test")
        self.assertEqual((entry["state"], entry["status_id"], entry["status_url"]),
                         ("unknown", "key-1", EDIT))
        self.title.evaluate.return_value = "A B"
        self.session.entry = entry
        self.assertIsNone(self.session.extract_draft_at(EDIT.replace("key-1", "other")))
        with patch("note_cli.posting_page", return_value=nullcontext(self.page)):
            result, = reconcile_note(self.state, PROFILE, self.site, [entry], self.wait, self.root)
        self.assertEqual(result["state"], "confirmed")

    def test_missing_url(self):
        entry = self.state.reserve(self.entry["id"])
        result, = reconcile_note(self.state, PROFILE, self.site, [entry], self.wait, self.root)
        self.assertEqual(result["state"], "needs_human")
