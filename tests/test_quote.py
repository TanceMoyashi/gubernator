"""Quote ledger, target parsing and browser tests.

Public surface: unittest cases.
Dependencies: post_state, post_cli and the example quote plugin.
"""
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

from post_cli import parse_reply_target, send
from post_state import PostState

PROFILE = {"name": "test", "expected_account": {"service": "example", "account_id": "alice"}}
NOW = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
TARGET = {"id": "9", "url": "https://example.test/bob/item/9", "author": "bob"}
TARGET_ITEM = {"id": "9", "url": TARGET["url"], "text": "target body",
               "time": NOW.isoformat(), "author": "bob", "author_matches": True}


# ============================================================
# § 引用台帳
# ============================================================
class QuoteStateTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "rate.json"
        self.config.write_text(json.dumps({
            "defaults": {"post": {"hour": 1, "day": 2}, "quote": {"hour": 1, "day": 2},
                         "reaction": {"hour": 5, "day": 12}},
            "consecutive_failures": 3, "reconcile_minutes": 10,
        }))
        self.current = NOW
        self.state = PostState(self.root / "state", self.config, lambda: self.current)

    def draft(self, body="quote text", target=TARGET):
        return self.state.draft(PROFILE, body, [], operation="quote", quote_to=target)

    def test_draft_stores_target_and_validates(self):
        entry = self.draft()
        self.assertEqual(entry["operation"], "quote")
        self.assertEqual(entry["quote_of_id"], "9")
        self.assertEqual(entry["quote_of_url"], TARGET["url"])
        self.assertEqual(entry["quote_of_author"], "bob")
        post = self.state.draft(PROFILE, "plain", [])
        self.assertNotIn("quote_of_id", post)
        with self.assertRaisesRegex(ValueError, "quote target"):
            self.state.draft(PROFILE, "x", [], operation="quote")
        with self.assertRaisesRegex(ValueError, "id, a URL and an author"):
            self.state.draft(PROFILE, "x", [], operation="quote",
                             quote_to={"id": "9", "url": "", "author": "bob"})
        with self.assertRaisesRegex(ValueError, "Only quote drafts"):
            self.state.draft(PROFILE, "x", [], operation="post", quote_to=TARGET)
        with self.assertRaisesRegex(ValueError, "Unknown operation"):
            self.state.draft(PROFILE, "x", [], operation="teleport")

    def test_quote_quota_is_independent_from_post(self):
        self.state.reserve(self.state.draft(PROFILE, "post body", [])["id"])
        self.state.reserve(self.draft()["id"])
        second = self.draft("another quote")
        with self.assertRaisesRegex(ValueError, "hour"):
            self.state.reserve(second["id"])
        usage = self.state.limits("test")["operations"]
        self.assertEqual(usage["quote"]["hour"]["used"], 1)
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


# ============================================================
# § 対象の正規化
# ============================================================
class ParseTargetTest(unittest.TestCase):
    def test_quote_section(self):
        site = {"id_pattern": r"/status/(\d+)", "quote": {
            "home_url": "https://example.test/",
            "target_url_template": "https://example.test/{author}/status/{id}"}}
        url = "https://example.test/bob/status/123"
        for result in (parse_reply_target(site, "123", "@bob", section="quote"),
                       parse_reply_target(site, url + "?ref=share", section="quote")):
            self.assertEqual(result, {"id": "123", "author": "bob", "url": url})


# ============================================================
# § 引用セッション
# ============================================================
class QuoteBrowserTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "rate.json"
        self.config.write_text(json.dumps({
            "defaults": {"post": {"hour": 5, "day": 20}, "quote": {"hour": 5, "day": 20},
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
        keys = ("composer", "body", "close", "submit", "discard", "quote_menu", "profile_link")
        self.targets = {key: Mock() for key in keys}
        for target in self.targets.values():
            target.first.element_handle.return_value.evaluate.return_value = False
        self.targets["submit"].element_handles.return_value = [Mock()]
        self.targets["profile_link"].first.get_attribute.return_value = "/alice"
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
            "quote": {"home_url": self.page.url, "plugin": "example_quote.py",
                      "confirmation_wait_seconds": 0,
                      "target_url_template": "https://example.test/{author}/status/{id}",
                      "selectors": {key: key for key in self.targets}},
        }

    def draft(self, body="quote text"):
        return self.state.draft(PROFILE, body, [], operation="quote", quote_to=TARGET)

    def account(self, evaluate):
        return "alice", "verified"

    def test_dry_run_never_clicks_submit_and_uses_no_quota(self):
        site = self.setup_browser()
        with patch("post_cli.posting_page", self.browser), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")
        ):
            result = send(self.state, PROFILE, site, self.draft(), True, "extract",
                          self.account, self.root, operation="quote")
        self.targets["submit"].first.click.assert_not_called()
        self.targets["quote_menu"].first.element_handle.return_value.click.assert_called_once()
        self.assertEqual((result["state"], result["note"]), ("planned", "dry_run"))
        usage = self.state.limits("test")["operations"]
        self.assertEqual(usage["quote"]["hour"]["used"], 0)
        self.assertEqual(usage["post"]["hour"]["used"], 0)

    def test_send_confirms_via_profile(self):
        site = self.setup_browser()
        quote_item = {"id": "10", "url": "https://example.test/alice/status/10",
                      "text": "quote text", "time": NOW.isoformat(), "author": "alice"}

        def plugin(path, dispatch, job):
            self.assertEqual(job["operation"], "quote")
            dispatch("fill")
            dispatch("submit")
            self.page_items = [quote_item]
            dispatch("extract_profile")

        with patch("post_cli.posting_page", self.browser), patch(
            "post_cli.run_plugin", plugin
        ), patch.dict(os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")):
            result = send(self.state, PROFILE, site, self.draft(), False, "extract",
                          self.account, self.root, operation="quote")
        self.targets["submit"].first.click.assert_called_once()
        self.assertEqual((result["state"], result["status_id"]), ("confirmed", "10"))
        usage = self.state.limits("test")["operations"]
        self.assertEqual(usage["quote"]["day"]["used"], 1)
        self.assertEqual(usage["post"]["day"]["used"], 0)

    def test_send_refuses_wrong_target_author(self):
        site = self.setup_browser()
        self.page_items = [{**TARGET_ITEM, "author": "carol"}]
        with patch("post_cli.posting_page", self.browser), patch.dict(
            os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")
        ), self.assertRaisesRegex(RuntimeError, "author differs"):
            send(self.state, PROFILE, site, self.draft(), False, "extract",
                 self.account, self.root, operation="quote")
        self.targets["submit"].first.click.assert_not_called()

    def test_send_refuses_media(self):
        site = self.setup_browser()
        (self.root / "pic.png").write_bytes(b"png")
        plugin = Mock(side_effect=AssertionError("plugin must not run"))
        with patch.dict(os.environ, TABCTL_POST_MEDIA=str(self.root),
                        TABCTL_PLUGIN_DIR=str(ROOT / "local")), \
                patch("post_cli.posting_page", self.browser), \
                patch("post_cli.run_plugin", plugin):
            entry = self.state.draft(PROFILE, "quote text", ["pic.png"],
                                     operation="quote", quote_to=TARGET)
            with self.assertRaisesRegex(RuntimeError, "not supported"):
                send(self.state, PROFILE, site, entry, True, "extract",
                     self.account, self.root, operation="quote")
        plugin.assert_not_called()
        entry, = self.state.entries("test")
        self.assertEqual(entry["state"], "planned")
        self.assertEqual(self.state.limits("test")["operations"]["quote"]["hour"]["used"], 0)
