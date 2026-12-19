"""Mastodon integration tests.

Responsibilities: check sample configuration, routing and browser safeguards.
Public surface: unittest test cases.
Dependencies: action_cli, browser_profiles, mastodon_session, post_cli, search_cli.
"""
import json
import os
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import action_cli
import post_cli
from browser_profiles import load_browser_profiles
from mastodon_session import (
    MastodonFollowSession, MastodonPostSession, MastodonReactionSession, MastodonReplySession,
)
from posting_session import TargetUnavailable
from search_cli import validate_search_site

SITES = json.loads((ROOT / "local/site_profiles.example.json").read_text())["profiles"]
SITE = next(site for site in SITES if site.get("service") == "mastodon")
URL = "https://mstdn.jp/@alice/12345"


# ============================================================
# § サイト定義・登録表と対象の解析
# ============================================================
class MastodonConfigTest(unittest.TestCase):
    def test_site(self):
        self.assertEqual(SITE["account_check"]["service"], "mastodon")
        for operation in ("post", "reply", "reaction", "follow"):
            config = SITE[operation]
            self.assertTrue(config["home_url"])
            self.assertTrue((ROOT / "local" / config["plugin"]).is_file())
        for operation in ("post", "reply"):
            self.assertTrue({"composer", "body", "submit", "close"} <= SITE[operation]["selectors"].keys())
        self.assertIn("profile_link", SITE["post"]["selectors"])
        validate_search_site(SITE)

    def test_registry_before_login(self):
        profiles = [{"name": "mastodon", "expected_account": None, "cdp_port": 9232,
                     "user_data_dir": "/home/op/profiles/mastodon"}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profiles.json"
            path.write_text(json.dumps({"profiles": profiles}))
            self.assertEqual(load_browser_profiles(path), profiles)

    def test_reply_target(self):
        target = post_cli.parse_reply_target(SITE, URL)
        self.assertEqual(target["id"], "12345")
        self.assertEqual(target["author"], "alice")
        self.assertEqual(target["url"], URL)
        self.assertEqual(post_cli.parse_reply_target(SITE, "12345", "alice")["url"], URL)
        with self.assertRaises(ValueError):
            post_cli.parse_reply_target(SITE, "https://other.test/@alice/12345")
        with self.assertRaises(ValueError):
            post_cli.parse_reply_target(SITE, "https://mstdn.jp/@/12345")

    def test_reply_target_with_author(self):
        for author in ("alice", "@alice"):
            target = post_cli.parse_reply_target(SITE, URL, author)
            self.assertEqual(target["id"], "12345")
        with self.assertRaises(ValueError):
            post_cli.parse_reply_target(SITE, URL, "bob")

    def test_follow_target(self):
        for raw in ("https://mstdn.jp/@alice", "https://mstdn.jp/@alice/", "@alice", "alice"):
            target = action_cli.parse_follow_target(SITE, raw)
            self.assertEqual(target["account"], "alice")
            self.assertEqual(target["url"], "https://mstdn.jp/@alice")
        with self.assertRaises(ValueError):
            action_cli.parse_follow_target(SITE, "https://other.test/@alice")


# ============================================================
# § セッションの選択とブラウザ操作
# ============================================================
class MastodonSessionTest(unittest.TestCase):
    def setUp(self):
        self.state = Mock(config={"reconcile_minutes": 10})
        self.page = Mock(url="https://mstdn.jp/@alice")
        self.entry = {"service": "mastodon", "account_id": "writer", "id": "draft",
                      "body": "hello", "media": [], "media_hashes": []}
        self.account = Mock(return_value=("writer", None))

    def session(self, cls, operation, **fields):
        return cls(self.state, self.page, SITE, {**self.entry, **fields}, [], True,
                   "extract", self.account, None, config=SITE[operation])

    def action(self, operation, desired, **fields):
        entry = {**self.entry, "desired": desired, **fields}
        return action_cli._session(self.state, self.page, SITE, entry, True, "extract",
                                   self.account, None, None, operation)

    def test_send_selects_session(self):
        item = {"id": "12345", "author": "@alice", "author_matches": True}
        self.page.evaluate.side_effect = lambda js: [item] if js == "extract" else False

        def plugin(path, dispatch, job):
            session = dispatch.__self__
            self.assertIsInstance(session, cls)
            session.reached = True
            dispatch("finish_cleanup")

        self.page.locator.return_value.first.evaluate.return_value = ""
        self.page.locator.return_value.first.count.return_value = 0
        self.page.locator.return_value.element_handles.return_value = []
        for operation, cls in (("post", MastodonPostSession), ("reply", MastodonReplySession)):
            entry = dict(self.entry, operation=operation, reply_to_url=URL,
                         reply_to_id="12345", reply_to_author="@alice")
            with self.subTest(operation=operation), patch.dict(
                os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")
            ), patch("post_cli.posting_page", return_value=nullcontext(self.page)), patch(
                "post_cli.run_plugin", side_effect=plugin
            ) as run, patch("post_cli.load_plugin_settings", return_value=None):
                post_cli.send(self.state, {}, SITE, entry, True, "extract", self.account,
                              None, operation=operation)
                run.assert_called_once()

    def test_profile_confirmation(self):
        session = self.session(MastodonPostSession, "post")
        self.page.evaluate.return_value = False
        session._collect_match = Mock()
        session.extract_profile(wait_for_match=True)
        self.assertEqual(self.page.goto.call_args.args[0], "https://mstdn.jp/@writer")
        self.account.assert_called_once()
        session._collect_match.assert_called_once_with(True)

    def test_permalink_scope(self):
        session = self.session(MastodonReplySession, "reply", reply_to_url=URL)
        link, articles = Mock(), Mock()
        self.page.locator.side_effect = lambda selector, **kw: articles if kw else link
        articles.count.return_value = 1
        self.assertIs(session._target_article(), articles)
        self.assertIn("/@alice/12345", self.page.locator.call_args_list[0].args[0])
        self.page.locator.assert_called_with(SITE["item_selector"], has=link)
        reaction = self.action("reaction", "liked", target_url=URL)
        self.assertIsInstance(reaction, MastodonReactionSession)
        reaction.state_locator("liked")
        articles.locator.assert_called_once_with(SITE["reaction"]["selectors"]["liked"])
        for count in (0, 2):
            articles.count.return_value = count
            with self.assertRaises(ValueError):
                session._target_article()

    def test_follow_state(self):
        session = self.action("follow", "following", target_account="alice")
        self.assertIsInstance(session, MastodonFollowSession)
        scope = self.page.locator.return_value
        button = Mock()
        handles = scope.locator.return_value.element_handles
        handles.return_value = [button]
        button.inner_text.return_value = "フォロー中"
        self.assertEqual(session._read_once(), "following")
        scope.locator.assert_called_once_with("button.button")
        for label in ("フォロー", "  FoLLoW\n"):
            button.inner_text.return_value = label
            self.assertIs(session._toggle("not_following"), button)
        button.inner_text.return_value = "フォロー申請中"
        with self.assertRaisesRegex(TargetUnavailable, "classify"):
            session._read_once()
        handles.return_value = [button, Mock()]
        with self.assertRaisesRegex(TargetUnavailable, "unique"):
            session._read_once()

    def test_follow_target(self):
        session = self.action("follow", "following", target_account="alice")
        session._state_button = Mock(side_effect=[TargetUnavailable(), ("following", Mock())])
        session.verify_target()
        self.page.wait_for_timeout.assert_called_once_with(500)
        self.page.url = "https://mstdn.jp/@bob"
        with self.assertRaisesRegex(TargetUnavailable, "differs"):
            session.verify_target()
        session.entry["target_account"] = "bob"
        session.entry["account_id"] = "@Bob"
        with self.assertRaisesRegex(TargetUnavailable, "yourself"):
            session.verify_target()

    def test_cleanup(self):
        session = self.session(MastodonReplySession, "reply")
        controls = Mock()
        controls.close.count.return_value = 1
        controls.close.is_visible.return_value = True
        session.locator = lambda name: getattr(controls, name)
        session.body_text = Mock(return_value="")
        self.page.locator.return_value.element_handles.return_value = []
        with self.assertRaisesRegex(ValueError, "dry-run"):
            session.dispatch("finish_cleanup")
        session.reached = True
        session.dispatch("finish_cleanup")
        self.assertTrue(session.cleaned)
        self.assertEqual(controls.close.element_handle.return_value.method_calls,
                         [call.click()])
        self.assertEqual(controls.body.element_handle.return_value.method_calls,
                         [call.click()])
        self.assertEqual(controls.method_calls, [
            call.close.count(), call.close.is_visible(), call.close.element_handle(),
            call.body.element_handle(),
            call.body.press("Control+A"), call.body.press("Backspace"),
        ])

    def test_cleanup_submit_overlap(self):
        session = self.session(MastodonPostSession, "post")
        session.reached = True
        session.body_text = Mock(return_value="")
        self.page.locator.return_value.element_handles.return_value = [Mock()]
        with self.assertRaisesRegex(ValueError, "overlaps"):
            session.dispatch("finish_cleanup")
        self.assertFalse(session.cleaned)

    def test_cleanup_body_is_submit(self):
        config = json.loads(json.dumps(SITE["post"]))
        config["selectors"]["body"] = config["selectors"]["submit"]
        session = MastodonPostSession(self.state, self.page, SITE, self.entry, [], True,
                                      "extract", self.account, None, config=config)
        session.reached = True
        with self.assertRaisesRegex(ValueError, "must differ"):
            session.dispatch("finish_cleanup")
        self.assertFalse(session.cleaned)

    def test_permalink_rejects_bad_path(self):
        session = self.session(MastodonReplySession, "reply",
                               reply_to_url="https://mstdn.jp/@alice/123'45")
        with self.assertRaisesRegex(ValueError, "permalink"):
            session._target_article()

    def test_cleanup_rejects_media(self):
        session = self.session(MastodonPostSession, "post")
        session.reached = True
        session.paths = ["/tmp/image.png"]
        with self.assertRaisesRegex(ValueError, "media"):
            session.dispatch("finish_cleanup")
        self.assertFalse(session.cleaned)

    def test_reconcile_selects_session(self):
        entry = dict(self.entry, operation="post", state="unknown")
        with patch("post_cli.posting_page", return_value=nullcontext(self.page)), patch(
            "post_cli.MastodonPostSession"
        ) as cls, patch("post_cli.load_plugin_settings", return_value=None):
            cls.return_value.extract_profile.return_value = {"id": "1"}
            post_cli.reconcile(self.state, {}, SITE, [entry], "extract", self.account,
                               None, operation="post")
            cls.assert_called_once()
            cls.return_value.extract_profile.assert_called_once()

    def test_reconcile_reply_selects_session(self):
        entry = dict(self.entry, operation="reply", state="unknown",
                     reply_to_url=URL, reply_to_id="12345", reply_to_author="@alice")
        with patch("post_cli.posting_page", return_value=nullcontext(self.page)), patch(
            "post_cli.MastodonReplySession"
        ) as cls, patch("post_cli.load_plugin_settings", return_value=None):
            cls.return_value.extract_conversation.return_value = {"id": "9"}
            post_cli.reconcile(self.state, {}, SITE, [entry], "extract", self.account,
                               None, operation="reply")
            cls.assert_called_once()
            cls.return_value.extract_conversation.assert_called_once()

    def test_cleanup_rejects_remaining_text(self):
        session = self.session(MastodonPostSession, "post")
        session.reached = True
        self.page.locator.return_value.element_handles.return_value = []
        session.body_text = Mock(return_value="still here")
        with self.assertRaisesRegex(ValueError, "could not be cleared"):
            session.dispatch("finish_cleanup")
        self.assertFalse(session.cleaned)
