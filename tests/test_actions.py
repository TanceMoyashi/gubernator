"""Check action ledger invariants and desired-state workflows.

Public surface: unittest cases.
Dependencies: action_cli, action_session, post_state and example plugins.
"""
import os
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from action_cli import parse_follow_target, reconcile_action, send_action
from action_session import FollowSession, ReactionSession, TargetUnavailable
from post_state import PostState

PROFILE = {"name": "test", "expected_account": {"service": "example", "account_id": "alice"}}
HOME = "https://example.test/"
POST = {"id": "9", "author": "bob", "url": HOME + "bob/status/9"}
ACCOUNT = {"account": "bob", "url": HOME + "bob"}
SITE = {
    "account_check": {"js": "account"}, "item_selector": "article",
    "reaction": {"home_url": HOME, "plugin": "example_reaction.py",
                 "selectors": {"liked": "unlike", "unliked": "like"}},
    "follow": {"home_url": HOME, "plugin": "example_follow.py",
               "profile_url_template": HOME + "{account}",
               "selectors": {"following": "unfollow", "not_following": "follow",
                             "scope": "main", "confirm": "confirm"}},
}


# ============================================================
# § 台帳と対象の正規化
# ============================================================
class ActionFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = PostState(self.root, ROOT / "config/rate_limits.json")

    def draft(self, op="reaction", desired=None):
        target, default = (POST, "liked") if op == "reaction" else (ACCOUNT, "following")
        return self.state.draft(PROFILE, "", [], operation=op, target=target, desired=desired or default)


class ActionStateTest(ActionFixture):
    def test_drafts(self):
        for op, target, desired in (("reaction", POST, "liked"), ("follow", ACCOUNT, "following")):
            with patch("post_state.media_files", side_effect=AssertionError):
                entry = self.draft(op)
            for key, value in target.items():
                self.assertEqual(entry["target_" + key], value)
            self.assertEqual((entry["desired"], entry["media"], entry["media_hashes"]), (desired, [], []))
            for body, media, obj, value in (("x", [], target, desired), ("", ["file"], target, desired),
                                            ("", [], {}, desired), ("", [], target, "invalid"),
                                            ("", [], target, None)):
                with self.assertRaises(ValueError):
                    self.state.draft(PROFILE, body, media, operation=op, target=obj, desired=value)
        for extra in ({"target": POST}, {"desired": "liked"}, {"quote_to": POST}):
            with self.assertRaises(ValueError):
                self.state.draft(PROFILE, "body", [], **extra)

    def test_quota_and_duplicates(self):
        for op, opposite in (("reaction", "unliked"), ("follow", "not_following")):
            self.state.reserve(self.draft(op)["id"])
            with self.assertRaisesRegex(ValueError, "unknown submission"):
                self.state.start("test", self.draft(op)["id"])
            self.state.start("test", self.draft(op, opposite)["id"])
        usage = self.state.limits("test")["operations"]
        for op in ("reaction", "follow", "post"):
            self.assertEqual(usage[op]["hour"]["used"], int(op != "post"))

    def test_already_satisfied(self):
        for op in ("reaction", "follow"):
            entry = self.draft(op)
            with self.assertRaises(ValueError):
                self.state.transition(entry["id"], "confirmed", "confirmed")
            result = self.state.transition(entry["id"], "confirmed", "already_satisfied")
            self.assertIsNotNone(result["confirmed_at"])
            self.assertIsNone(result["submitted_at"])
        post = self.state.draft(PROFILE, "body", [])
        with self.assertRaises(ValueError):
            self.state.transition(post["id"], "confirmed", "already_satisfied")

    def test_attempt_protection(self):
        key = self.draft()["id"]
        self.state.reserve(key)
        verify = Mock()
        with self.state.action_gate(key, verify):
            pass
        self.assertEqual(self.state.entries("test")[0]["note"], "action_attempted")
        for gate in (self.state.action_gate, self.state.submit_gate):
            with self.assertRaisesRegex(ValueError, "already attempted"), gate(key, verify):
                self.fail()
        verify.assert_called_once()
        with self.assertRaises(ValueError):
            self.state.transition(key, "failed", "error")

    def test_follow_target(self):
        for target in ("@bob", "bob", HOME + "bob/?ref=share"):
            self.assertEqual(parse_follow_target(SITE, target), ACCOUNT)
        for target in ("@", "b ob", "a/b", "@@bob", "bob?x=1", "bob#frag",
                       HOME, HOME + "bob/posts", "https://other.test/bob"):
            with self.assertRaises(ValueError):
                parse_follow_target(SITE, target)

    def test_follow_duplicate_ignores_case(self):
        first = self.state.draft(PROFILE, "", [], operation="follow",
                                 target={"account": "Bob", "url": HOME + "Bob"},
                                 desired="following")
        self.state.reserve(first["id"])
        second = self.state.draft(PROFILE, "", [], operation="follow",
                                  target=ACCOUNT, desired="following")
        with self.assertRaisesRegex(ValueError, "unknown submission"):
            self.state.start("test", second["id"])


# ============================================================
# § モックページとプラグイン
# ============================================================
class ActionBrowserTest(ActionFixture):
    def setUp(self):
        super().setUp()
        self.page = Mock(url=ACCOUNT["url"])
        self.page.evaluate.return_value = [{**POST, "author_matches": True}]
        self.article = Mock()
        self.article.count.return_value = 1
        self.controls = {key: Mock() for key in ("like", "unlike", "follow", "unfollow", "main", "confirm")}
        for control in self.controls.values():
            control.first = control
        self.page.locator.side_effect = lambda selector, **kw: (
            self.article if "has" in kw else self.controls.get(selector, Mock()))
        self.article.locator.side_effect = self.controls.__getitem__
        self.controls["main"].locator.side_effect = self.controls.__getitem__
        self.controls["like"].count.return_value = 1
        self.controls["unlike"].count.return_value = 0
        self.bob, self.other = Mock(), Mock()
        self.bob.get_attribute.return_value = "Follow @BOB"
        self.other.get_attribute.return_value = "Following @other"
        self.controls["follow"].element_handles.return_value = [self.bob]
        self.controls["unfollow"].element_handles.return_value = [self.other]
        self.account = lambda evaluate: ("alice", "verified")
        for context in (patch.dict(os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")),
                        patch("action_cli.posting_page", return_value=nullcontext(self.page))):
            context.start()
            self.addCleanup(context.stop)

    def send(self, entry, dry=False):
        return send_action(self.state, PROFILE, SITE, entry, dry, "extract",
                           self.account, self.root, entry["operation"])

    def session(self, op):
        cls = FollowSession if op == "follow" else ReactionSession
        return cls(self.state, self.page, SITE, self.draft(op), [], True, "extract",
                   self.account, self.root, config=SITE[op])

    def test_dry_runs(self):
        for op in ("reaction", "follow"):
            result = self.send(self.draft(op), True)
            self.assertEqual((result["state"], result["note"]), ("planned", "dry_run"))
            self.assertEqual(self.state.limits("test")["operations"][op]["hour"]["used"], 0)
        self.controls["like"].click.assert_not_called()
        self.bob.click.assert_not_called()
        self.other.click.assert_not_called()

    def test_reaction(self):
        def toggle():
            self.controls["like"].count.return_value = 0
            self.controls["unlike"].count.return_value = 1

        self.controls["like"].click.side_effect = toggle
        result = self.send(self.draft())
        self.assertEqual((result["state"], result["resulting_state"]), ("confirmed", "liked"))
        self.controls["like"].click.assert_called_once()

    def test_already_satisfied_skips_plugin(self):
        with patch("action_cli.run_plugin") as plugin:
            result = self.send(self.draft(desired="unliked"))
        plugin.assert_not_called()
        self.assertEqual((result["state"], result["note"]), ("confirmed", "already_satisfied"))
        self.assertEqual(self.state.limits("test")["operations"]["reaction"]["hour"]["used"], 0)

    def test_follow_binding(self):
        session = self.session("follow")
        self.assertEqual(session._state_button(), ("not_following", self.bob))
        self.other.get_attribute.return_value = "Following @bob"
        with self.assertRaises(TargetUnavailable):
            session.verify_target()

    def test_follow_click_and_confirm(self):
        def toggle():
            self.controls["follow"].element_handles.return_value = []
            self.controls["unfollow"].element_handles.return_value = [self.bob, self.other]

        self.bob.click.side_effect = toggle
        result = self.send(self.draft("follow"))
        self.assertEqual(result["resulting_state"], "following")
        self.bob.click.assert_called_once()
        self.other.click.assert_not_called()
        self.controls["confirm"].first.click.assert_called_once()

    def test_confirm_without_apply_still_confirms(self):
        def plugin(path, dispatch, job):
            # The state reached the desired value between open_target and
            # the plugin run, so the plugin confirms without applying.
            self.controls["like"].count.return_value = 0
            self.controls["unlike"].count.return_value = 1
            dispatch("confirm_state")

        with patch("action_cli.run_plugin", plugin):
            result = self.send(self.draft())
        self.assertEqual((result["state"], result["resulting_state"]), ("confirmed", "liked"))
        self.controls["like"].click.assert_not_called()

    def test_ambiguous_state_and_disallowed_methods(self):
        session = self.session("reaction")
        self.controls["unlike"].count.return_value = 1
        with self.assertRaisesRegex(ValueError, "Could not determine"):
            session.read_state()
        self.assertEqual(self.page.wait_for_timeout.call_count, 10)
        for method in ("submit", "navigate", "click", "fill", "extract_profile", "finish_cleanup"):
            with self.assertRaises(ValueError):
                session.dispatch(method)

    def test_uncertain_click_then_reconcile(self):
        with self.assertRaisesRegex(RuntimeError, "could not be confirmed"):
            self.send(self.draft())
        entry, = self.state.entries("test")
        self.assertEqual((entry["state"], entry["note"]), ("unknown", "confirmation_pending"))
        self.controls["like"].count.return_value = 0
        self.controls["unlike"].count.return_value = 1
        result, = reconcile_action(self.state, PROFILE, SITE, [entry], "extract",
                                   self.account, self.root, "reaction")
        self.assertEqual((result["note"], result["resulting_state"]), ("reconciled", "liked"))
