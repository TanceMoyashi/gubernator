import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from post_cli import ReplySession, parse_reply_target, reconcile, run_post, send
from post_state import PostState

PROFILE = {"name": "test", "expected_account": {"service": "example", "account_id": "alice"}}
NOW = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
TARGET = {"id": "9", "url": "https://example.test/bob/item/9", "author": "bob"}
TARGET_ITEM = {"id": "9", "url": TARGET["url"], "text": "target body",
               "time": NOW.isoformat(), "author": "bob", "author_matches": True}


class ReplyStateTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "rate.json"
        self.config.write_text(json.dumps({
            "defaults": {"post": {"hour": 1, "day": 2}, "reply": {"hour": 1, "day": 2},
                         "reaction": {"hour": 5, "day": 12}},
            "consecutive_failures": 3, "reconcile_minutes": 10,
        }))
        self.current = NOW
        self.state = PostState(self.root / "state", self.config, lambda: self.current)

    def draft(self, body="reply text", target=TARGET):
        return self.state.draft(PROFILE, body, [], operation="reply", reply_to=target)

    def test_draft_stores_target_and_validates(self):
        entry = self.draft()
        self.assertEqual(entry["operation"], "reply")
        self.assertEqual(entry["reply_to_id"], "9")
        self.assertEqual(entry["reply_to_url"], TARGET["url"])
        self.assertEqual(entry["reply_to_author"], "bob")
        post = self.state.draft(PROFILE, "plain", [])
        self.assertNotIn("reply_to_id", post)
        with self.assertRaisesRegex(ValueError, "reply target"):
            self.state.draft(PROFILE, "x", [], operation="reply")
        with self.assertRaisesRegex(ValueError, "id, a URL and an author"):
            self.state.draft(PROFILE, "x", [], operation="reply",
                             reply_to={"id": "9", "url": "", "author": "bob"})
        with self.assertRaisesRegex(ValueError, "Only reply drafts"):
            self.state.draft(PROFILE, "x", [], operation="post", reply_to=TARGET)
        with self.assertRaisesRegex(ValueError, "Unknown operation"):
            self.state.draft(PROFILE, "x", [], operation="teleport")

    def test_reply_quota_is_independent_from_post(self):
        self.state.reserve(self.state.draft(PROFILE, "post body", [])["id"])
        self.state.reserve(self.draft()["id"])
        second = self.draft("another reply")
        with self.assertRaisesRegex(ValueError, "hour"):
            self.state.reserve(second["id"])
        usage = self.state.limits("test")["operations"]
        self.assertEqual(usage["reply"]["hour"]["used"], 1)
        self.assertEqual(usage["post"]["hour"]["used"], 1)
        self.current += timedelta(hours=1)
        self.state.reserve(second["id"])

    def test_unknown_duplicate_is_scoped_to_target(self):
        self.state.reserve(self.draft()["id"])
        same_target = self.draft()
        with self.assertRaisesRegex(ValueError, "unknown submission"):
            self.state.start("test", same_target["id"])
        other = self.draft(target={**TARGET, "id": "11",
                                   "url": "https://example.test/bob/item/11"})
        started = self.state.start("test", other["id"], dry_run=True)
        self.assertEqual(started["id"], other["id"])


class ParseTargetTest(unittest.TestCase):
    SITE = {"id_pattern": r"/status/(\d+)",
            "reply": {"home_url": "https://example.test/",
                      "target_url_template": "https://example.test/{author}/status/{id}"}}

    def test_url_with_query_and_trailing_slash(self):
        result = parse_reply_target(
            self.SITE, "https://example.test/Bob/status/123/?ref=share")
        self.assertEqual(result, {"id": "123", "author": "Bob",
                                  "url": "https://example.test/Bob/status/123"})

    def test_author_agreement_and_at_prefix(self):
        result = parse_reply_target(self.SITE, "https://example.test/bob/status/123", "@BOB")
        self.assertEqual(result["author"], "BOB")
        with self.assertRaisesRegex(ValueError, "disagrees"):
            parse_reply_target(self.SITE, "https://example.test/bob/status/123", "robert")
        with self.assertRaisesRegex(ValueError, "outside the site's origin"):
            parse_reply_target(self.SITE, "https://other.test/bob/status/123")

    def test_bare_id_uses_template(self):
        result = parse_reply_target(self.SITE, "123", "bob")
        self.assertEqual(result["url"], "https://example.test/bob/status/123")

    def test_rejections(self):
        with self.assertRaisesRegex(ValueError, "requires --author"):
            parse_reply_target(self.SITE, "123")
        with self.assertRaisesRegex(ValueError, "does not contain a status ID"):
            parse_reply_target(self.SITE, "https://example.test/bob/profile")
        with self.assertRaisesRegex(ValueError, "Invalid reply target"):
            parse_reply_target(self.SITE, "ftp://example.test/bob/status/1")
        with self.assertRaisesRegex(ValueError, "requires a full target URL"):
            parse_reply_target({"id_pattern": r"/status/(\d+)", "reply": {}}, "123", "bob")


class ReplyBrowserTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "rate.json"
        self.config.write_text(json.dumps({
            "defaults": {"post": {"hour": 5, "day": 20}, "reply": {"hour": 5, "day": 20},
                         "reaction": {"hour": 5, "day": 12}},
            "consecutive_failures": 3, "reconcile_minutes": 10, "reconcile_max_scrolls": 0,
        }))
        self.current = NOW
        self.state = PostState(self.root / "state", self.config, lambda: self.current)
        self.page_items = [TARGET_ITEM]

    @contextmanager
    def browser(self, profile):
        yield self.page

    def setup_browser(self):
        self.page = Mock(url="https://example.test/home")
        keys = ("composer", "body", "close", "submit", "discard")
        self.targets = {key: Mock() for key in keys}
        for target in self.targets.values():
            target.first.element_handle.return_value.evaluate.return_value = False
        self.targets["submit"].element_handles.return_value = [Mock()]
        body = self.targets["body"].first
        body.evaluate.return_value = ""
        body.fill.side_effect = lambda text: setattr(body.evaluate, "return_value", text)
        self.composer_scope = Mock()
        self.composer_scope.count.return_value = 1
        handle = self.composer_scope.locator.return_value.first.element_handle.return_value
        handle.evaluate.return_value = False

        def locate(selector, **kwargs):
            if "has" in kwargs:
                return self.composer_scope
            if selector.startswith("a[href"):
                return Mock()
            return self.targets[selector]

        self.page.locator.side_effect = locate
        self.page.evaluate.side_effect = lambda script: (
            self.page_items if script == "extract" else [800, 600])
        return {
            "account_check": {"js": "account function"},
            "id_pattern": r"/status/(\d+)",
            "item_selector": "article",
            "post": {"home_url": self.page.url, "plugin": "example_post.py",
                     "selectors": {}},
            "reply": {"home_url": self.page.url, "plugin": "example_reply.py",
                      "confirmation_wait_seconds": 0,
                      "target_url_template": "https://example.test/{author}/status/{id}",
                      "selectors": {key: key for key in self.targets}},
        }

    def draft(self, body="reply text"):
        return self.state.draft(PROFILE, body, [], operation="reply", reply_to=TARGET)

    def account(self, evaluate):
        return "alice", "verified"

    def test_dry_run_never_clicks_submit_and_uses_no_quota(self):
        site = self.setup_browser()
        with patch("post_cli.posting_page", self.browser), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")
        ):
            result = send(self.state, PROFILE, site, self.draft(), True, "extract",
                          self.account, self.root, operation="reply")
        self.targets["submit"].first.click.assert_not_called()
        self.assertEqual((result["state"], result["note"]), ("planned", "dry_run"))
        usage = self.state.limits("test")["operations"]
        self.assertEqual(usage["reply"]["hour"]["used"], 0)
        self.assertEqual(usage["post"]["hour"]["used"], 0)

    def test_send_confirms_via_conversation(self):
        site = self.setup_browser()
        reply_item = {"id": "10", "url": "https://example.test/alice/status/10",
                      "text": "reply text", "time": NOW.isoformat(), "author": "alice"}

        def plugin(path, dispatch, job):
            self.assertEqual(job["operation"], "reply")
            dispatch("fill")
            dispatch("submit")
            self.page_items = [TARGET_ITEM, reply_item]
            dispatch("extract_conversation")

        with patch("post_cli.posting_page", self.browser), patch(
            "post_cli.run_plugin", plugin
        ), patch.dict(os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")):
            result = send(self.state, PROFILE, site, self.draft(), False, "extract",
                          self.account, self.root, operation="reply")
        self.targets["submit"].first.click.assert_called_once()
        self.assertEqual((result["state"], result["status_id"]), ("confirmed", "10"))
        usage = self.state.limits("test")["operations"]
        self.assertEqual(usage["reply"]["day"]["used"], 1)
        self.assertEqual(usage["post"]["day"]["used"], 0)

    def test_send_refuses_wrong_target_author(self):
        site = self.setup_browser()
        self.page_items = [{**TARGET_ITEM, "author": "carol"}]
        with patch("post_cli.posting_page", self.browser), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")
        ), self.assertRaisesRegex(RuntimeError, "author differs"):
            send(self.state, PROFILE, site, self.draft(), False, "extract",
                 self.account, self.root, operation="reply")
        self.targets["submit"].first.click.assert_not_called()
        entry, = self.state.entries("test")
        self.assertEqual(entry["state"], "planned")
        self.assertEqual(self.state.limits("test")["operations"]["reply"]["hour"]["used"], 0)

    def test_send_refuses_missing_target(self):
        site = self.setup_browser()
        self.page_items = []
        with patch("post_cli.posting_page", self.browser), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")
        ), self.assertRaisesRegex(RuntimeError, "not found"):
            send(self.state, PROFILE, site, self.draft(), False, "extract",
                 self.account, self.root, operation="reply")
        self.targets["submit"].first.click.assert_not_called()
        entry, = self.state.entries("test")
        self.assertEqual(entry["state"], "planned")

    def test_reconcile_reply_and_post_ignores_it(self):
        site = self.setup_browser()
        entry = self.state.reserve(self.draft()["id"])
        self.page_items = [TARGET_ITEM,
                           {"id": "10", "url": "https://example.test/alice/status/10",
                            "text": "reply text", "time": NOW.isoformat(), "author": "alice"}]
        with patch("post_cli.posting_page", self.browser):
            skipped = reconcile(self.state, PROFILE, site, [entry], "extract",
                                self.account, self.root, operation="post")
            self.assertEqual(skipped, [])
            self.assertEqual(self.state.entries("test")[0]["state"], "unknown")
            result, = reconcile(self.state, PROFILE, site, [entry], "extract",
                                self.account, self.root, operation="reply")
        self.assertEqual((result["state"], result["status_id"]), ("confirmed", "10"))

    def test_reply_session_rejects_extract_profile(self):
        site = self.setup_browser()
        session = ReplySession(self.state, self.page, site, self.draft(), [], True,
                               "extract", self.account, self.root, config=site["reply"])
        with self.assertRaisesRegex(ValueError, "extract_conversation"):
            session.dispatch("extract_profile")

    def test_reply_session_rejects_navigation_and_rechecks_target_at_submit(self):
        site = self.setup_browser()
        session = ReplySession(self.state, self.page, site, self.draft(), [], True,
                               "extract", self.account, self.root, config=site["reply"])
        with self.assertRaisesRegex(ValueError, "stay on the target page"):
            session.dispatch("navigate", target="home")
        session.dispatch("fill")
        self.page_items = []
        with self.assertRaisesRegex(ValueError, "not found"):
            session.dispatch("submit")
        self.targets["submit"].first.click.assert_not_called()

    def test_target_itself_does_not_confirm_the_reply(self):
        site = self.setup_browser()
        own_target = {"id": "9", "url": "https://example.test/alice/status/9", "author": "alice"}
        entry = self.state.draft(PROFILE, "reply text", [], operation="reply",
                                 reply_to=own_target)
        self.page_items = [{"id": "9", "url": own_target["url"], "text": "reply text",
                            "time": NOW.isoformat(), "author": "alice",
                            "author_matches": True}]

        def plugin(path, dispatch, job):
            dispatch("fill")
            dispatch("submit")
            dispatch("extract_conversation")

        with patch("post_cli.posting_page", self.browser), patch(
            "post_cli.run_plugin", plugin
        ), patch.dict(os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")), \
                self.assertRaisesRegex(RuntimeError, "could not be confirmed"):
            send(self.state, PROFILE, site, entry, False, "extract",
                 self.account, self.root, operation="reply")
        entry, = self.state.entries("test")
        self.assertEqual((entry["state"], entry["note"]), ("unknown", "confirmation_pending"))

    def test_reconcile_continues_past_unavailable_target(self):
        site = self.setup_browser()
        missing = self.state.reserve(self.state.draft(
            PROFILE, "gone", [], operation="reply",
            reply_to={"id": "7", "url": "https://example.test/bob/item/7",
                      "author": "bob"})["id"])
        present = self.state.reserve(self.draft("reply text")["id"])
        reply_item = {"id": "10", "url": "https://example.test/alice/status/10",
                      "text": "reply text", "time": NOW.isoformat(), "author": "alice"}
        batches = [[] for _ in range(5)] + [[TARGET_ITEM, reply_item] for _ in range(6)]

        def evaluate(script):
            if script != "extract":
                return [800, 600]
            return batches.pop(0) if batches else [TARGET_ITEM, reply_item]

        self.page.evaluate.side_effect = evaluate
        with patch("post_cli.posting_page", self.browser):
            results = reconcile(self.state, PROFILE, site, [missing, present], "extract",
                                self.account, self.root, operation="reply")
        by_id = {entry["id"]: entry for entry in results}
        self.assertEqual(by_id[missing["id"]]["state"], "needs_human")
        self.assertEqual(by_id[missing["id"]]["note"], "target_unavailable")
        self.assertEqual(by_id[present["id"]]["state"], "confirmed")

    def test_composer_is_bound_to_the_target_article(self):
        site = self.setup_browser()
        session = ReplySession(self.state, self.page, site, self.draft(), [], True,
                               "extract", self.account, self.root, config=site["reply"])
        session.locator("composer")
        calls = self.page.locator.call_args_list
        link_calls = [call for call in calls if call.args[0].startswith("a[href")]
        self.assertEqual(len(link_calls), 1)
        self.assertIn("a[href$='/status/9']", link_calls[0].args[0])
        self.assertIn("a[href*='/status/9?']", link_calls[0].args[0])
        self.assertTrue(any(call.args[0] == "article" and "has" in call.kwargs
                            for call in calls))
        self.composer_scope.count.return_value = 2
        with self.assertRaisesRegex(ValueError, "not unique"):
            session.locator("composer")

    def test_candidate_filter_reapplies_after_restart(self):
        site = self.setup_browser()
        session = ReplySession(self.state, self.page, site, self.draft(), [], True,
                               "extract", self.account, self.root, config=site["reply"])
        ancestor = {"id": "8", "author": "alice"}
        target = {"id": "9", "author": "bob"}
        reply = {"id": "10", "author": "alice"}
        session._restart_collection()
        self.assertEqual(session._candidate_items([ancestor, target]), [])
        self.assertEqual(session._candidate_items([reply]), [reply])
        # A fresh pass from the top must not re-admit the ancestor.
        session._restart_collection()
        self.assertEqual(session._candidate_items([ancestor]), [])
        self.assertEqual(session._candidate_items([ancestor, target, reply]), [reply])

    def test_ancestor_with_same_body_does_not_confirm(self):
        site = self.setup_browser()
        ancestor = {"id": "8", "url": "https://example.test/alice/status/8",
                    "text": "reply text", "time": NOW.isoformat(), "author": "alice",
                    "author_matches": True}
        reply_item = {"id": "10", "url": "https://example.test/alice/status/10",
                      "text": "reply text", "time": NOW.isoformat(), "author": "alice"}

        def plugin(path, dispatch, job):
            dispatch("fill")
            dispatch("submit")
            self.page_items = [ancestor, TARGET_ITEM, reply_item]
            dispatch("extract_conversation")

        with patch("post_cli.posting_page", self.browser), patch(
            "post_cli.run_plugin", plugin
        ), patch.dict(os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")):
            result = send(self.state, PROFILE, site, self.draft(), False, "extract",
                          self.account, self.root, operation="reply")
        self.assertEqual(result["status_id"], "10")

    def test_reconcile_propagates_infrastructure_failure(self):
        site = self.setup_browser()
        entry = self.state.reserve(self.draft()["id"])
        self.page.evaluate.side_effect = RuntimeError("CDP is down")
        with patch("post_cli.posting_page", self.browser), \
                self.assertRaisesRegex(RuntimeError, "CDP is down"):
            reconcile(self.state, PROFILE, site, [entry], "extract",
                      self.account, self.root, operation="reply")
        self.assertEqual(self.state.entries("test")[0]["state"], "unknown")

    def test_status_filters_by_operation(self):
        self.state.draft(PROFILE, "post body", [])
        self.draft()
        env = {"TABCTL_STATE_DIR": str(self.state.directory),
               "TABCTL_RATE_CONFIG": str(self.config)}
        for command, expected in (("post", "post"), ("reply", "reply")):
            args = argparse.Namespace(command=command, action="status", id=None)
            with patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as out:
                run_post(args, PROFILE, None, None, None, self.root)
            entries = json.loads(out.getvalue())
            self.assertEqual([entry["operation"] for entry in entries], [expected])


if __name__ == "__main__":
    unittest.main()
