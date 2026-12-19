"""Bluesky integration tests for multi-account routing and browser safeguards."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import action_cli
import bluesky_session as sky
import post_cli
import search_cli
import tabctl
from browser_profiles import load_browser_profiles
from post_state import PostState
from posting_session import ProfileExtractionError, TargetUnavailable

SITES = json.loads((ROOT / "local/site_profiles.example.json").read_text())["profiles"]
SITE = next(site for site in SITES if site.get("service") == "bluesky")
X = dict(SITES[0], service="x", account_check={"service": "x", "js": "() => 'writer'"})
PRIMARY = {"service": "x", "account_id": "writer"}
ACCOUNT = {"service": "bluesky", "account_id": "alice.bsky.social"}
MAIN = {"name": "main", "expected_account": PRIMARY, "expected_accounts": [PRIMARY, ACCOUNT],
        "cdp_port": 9222, "user_data_dir": "/home/op/.browser-profile"}
AUTHOR = "bob.bsky.social"
PROFILE = "https://bsky.app/profile/" + AUTHOR
URL = PROFILE + "/post/3abc"
SUBMITTED = "2026-12-13T12:23:00+00:00"


# ============================================================
# § サイト定義・登録表と対象の解析
# ============================================================
class BlueskyConfigTest(unittest.TestCase):
    def test_site(self):
        search_cli.validate_search_site(SITE)
        for operation in ("post", "reply", "reaction", "follow"):
            self.assertTrue((ROOT / "local" / SITE[operation]["plugin"]).is_file())
        for operation in ("post", "reply"):
            selectors = SITE[operation]["selectors"]
            self.assertTrue({"composer", "body", "submit", "close", "discard"} <= selectors.keys())
            self.assertFalse({"media", "media_ready"} & selectors.keys())
        self.assertIn("profile_link", SITE["post"]["selectors"])

    def test_registry(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profiles.json"
            path.write_text(json.dumps({"profiles": [MAIN]}))
            self.assertEqual(load_browser_profiles(path), [MAIN])

    def test_reply_target(self):
        expected = {"id": "3abc", "url": URL, "author": AUTHOR}
        for target, author in ((URL, None), (URL, AUTHOR), ("3abc", AUTHOR)):
            self.assertEqual(post_cli.parse_reply_target(SITE, target, author), expected)
        for target, author in ((URL, "alice"), ("3abc", None), (URL.replace("bsky.app", "other.test"), None)):
            with self.assertRaises(ValueError):
                post_cli.parse_reply_target(SITE, target, author)

    def test_follow_target(self):
        for raw in (AUTHOR, "@" + AUTHOR, PROFILE, PROFILE + "/"):
            self.assertEqual(action_cli.parse_follow_target(SITE, raw), {"account": AUTHOR, "url": PROFILE})
        with self.assertRaises(ValueError):
            action_cli.parse_follow_target(SITE, "https://other.test/profile/" + AUTHOR)

        for path in ("", "@profile/"):
            with self.assertRaises(ValueError):
                action_cli.parse_follow_target(SITE, "https://bsky.app/" + path + AUTHOR)

    def test_service_parsers(self):
        parser = argparse.ArgumentParser()
        commands = parser.add_subparsers()
        post_cli.add_reply_parser(commands)
        action_cli.add_action_parsers(commands)
        search_cli.add_search_parser(commands)
        for args in (["reply", "draft", "--target", URL, "--text", "hi"],
                     ["reaction", "draft", "--target", URL, "--state", "liked"],
                     ["follow", "draft", "--target", PROFILE, "--state", "following"],
                     ["search", "query"]):
            self.assertEqual(parser.parse_args(args + ["--service", "bluesky"]).service, "bluesky")

    def test_mixed_reconcile(self):
        for operation, module, run, method in (
            ("post", post_cli, post_cli.run_post, "reconcile"),
            ("reaction", action_cli, action_cli.run_action, "reconcile_action"),
        ):
            args = SimpleNamespace(command=operation, action="reconcile")
            entries = [dict(account, operation=operation, state="unknown", id=i)
                       for i, account in enumerate((PRIMARY, ACCOUNT, PRIMARY))]
            with self.subTest(operation=operation), patch.object(module, "PostState") as state, \
                    patch.object(module, method, side_effect=[[0, 2], [1]]) as reconcile, \
                    patch("builtins.print") as output:
                state.return_value.entries.return_value = entries
                run(args, MAIN, lambda: [X, SITE], lambda site: site["service"], None, None)
                self.assertEqual([call.args[2:5] for call in reconcile.call_args_list],
                                 [(X, entries[::2], "x"), (SITE, entries[1:2], "bluesky")])
                self.assertEqual(json.loads(output.call_args.args[0]), [0, 2, 1])
                reconcile.reset_mock()
                entries[1]["account_id"] = "unexpected"
                with self.assertRaisesRegex(RuntimeError, "Expected account differs from the ledger") as exc:
                    run(args, MAIN, lambda: [X, SITE], Mock(), None, None)
                self.assertIsInstance(exc.exception.__cause__, ValueError)
                reconcile.assert_not_called()

    def test_service_selection(self):
        sites = [SITE, X]
        for service, site, account in ((None, X, PRIMARY), ("bluesky", SITE, ACCOUNT)):
            self.assertEqual(post_cli._write_site_account(lambda: sites, MAIN, "reply", service),
                             (site, account))
            self.assertIs(search_cli.resolve_search_site(sites, MAIN, service), site)
            page = Mock()
            page.evaluate.return_value = account["account_id"]
            result = search_cli.soft_account_check(page, MAIN, site, lambda read: (read(), None))
            self.assertEqual(result, {"match": True, "expected": account["account_id"],
                                      "actual": account["account_id"]})
        self.assertEqual(post_cli._write_site_account(lambda: sites, {"expected_account": PRIMARY},
                                                      "reply"), (X, PRIMARY))
        for choices, service in ((SITES, "mastodon"), ([SITE, SITE], "bluesky"), ([X], "bluesky")):
            with self.assertRaises(ValueError):
                post_cli._write_site_account(lambda: choices, MAIN, "reply", service)
            with self.assertRaises(ValueError):
                search_cli.resolve_search_site(choices, MAIN, service)

    def test_post_draft(self):
        for service, expected in ((None, PRIMARY), ("bluesky", ACCOUNT)):
            with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, TABCTL_STATE_DIR=directory
            ), patch("builtins.print"):
                args = SimpleNamespace(action="draft", text="hello", media=None, service=service)
                post_cli.run_post(args, MAIN, lambda: [SITE, X], None, None, None)
                entry, = PostState().entries("main")
                self.assertEqual({key: entry[key] for key in expected}, expected)

    def test_id_patterns(self):
        for build in (tabctl.build_extract_js, search_cli.build_search_js):
            self.assertIn("^[a-z0-9]+$", build(SITE))
            self.assertIn("/^[0-9]+$/.test", build(X))
            self.assertIn("catch { return /^[0-9]+$/", build(dict(SITE, id_value_pattern="[")))

    def test_search_selector_overrides(self):
        self.assertEqual(search_cli.search_item_selector(SITE),
                         "div[role='link']:has([data-testid='postText'])")
        self.assertEqual(search_cli.search_text_selector(SITE), "[data-testid='postText']")
        self.assertEqual(search_cli.search_item_selector(X), X["item_selector"])
        self.assertEqual(search_cli.search_text_selector(X), X["text_selector"])
        js = search_cli.build_search_js(SITE)
        self.assertIn("div[role='link']:has([data-testid='postText'])", js)
        self.assertIn("[data-testid='postText']", js)
        # Sites without search-section overrides keep the top-level selectors.
        js_x = search_cli.build_search_js(X)
        self.assertIn(json.dumps(X["item_selector"]), js_x)
        self.assertNotIn("postText", js_x)
        bad = json.loads(json.dumps(SITE))
        bad["search"]["item_selector"] = ""
        with self.assertRaises(ValueError):
            search_cli.validate_search_site(bad)


# ============================================================
# § セッションの選択とブラウザ操作
# ============================================================
class BlueskySessionTest(unittest.TestCase):
    def setUp(self):
        self.state = Mock(config={"reconcile_minutes": 10})
        self.state.confirmed_status_ids.return_value = set()
        self.page = Mock(url=PROFILE)
        self.page.goto.side_effect = lambda url, **kw: setattr(self.page, "url", url)
        self.entry = dict(ACCOUNT, id="draft", body="hello", media=[], media_hashes=[],
                          submitted_at=SUBMITTED, reply_to_id="3abc", reply_to_author=AUTHOR,
                          reply_to_url=URL)
        self.account = Mock(return_value=(ACCOUNT["account_id"], None))
        self.thread = [{"handle": AUTHOR.upper(), "index": 2}]
        self.items = [{"id": "4def", "url": URL.replace(AUTHOR, ACCOUNT["account_id"]).replace(
            "3abc", "4def"), "text": "hello world"}]
        self.post = {"author": ACCOUNT["account_id"], "text": "hello world", "time": SUBMITTED}
        self.page.evaluate.side_effect = self.evaluate

    def evaluate(self, js, *args):
        return {sky._THREAD_FOCUS: self.thread, sky._CANDIDATES: self.items, sky._POST: self.post}.get(js, False)

    def session(self, cls=sky.BlueskyPostSession, operation="post"):
        return cls(self.state, self.page, SITE, self.entry, [], True, "extract",
                   self.account, None, config=SITE[operation])

    def action(self, operation, desired):
        entry = dict(self.entry, desired=desired, target_url=URL, target_author=AUTHOR,
                     target_id="3abc", target_account=AUTHOR)
        return action_cli._session(self.state, self.page, SITE, entry, True, "extract",
                                   self.account, None, None, operation)

    def test_send_selects_session(self):
        def plugin(path, dispatch, job):
            dispatch.__self__.reached = True
            dispatch("finish_cleanup")

        for operation, cls in (("post", sky.BlueskyPostSession), ("reply", sky.BlueskyReplySession)):
            with patch.dict(os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")), patch(
                "post_cli.posting_page", return_value=nullcontext(self.page)
            ), patch("post_cli.run_plugin", side_effect=plugin) as run, patch(
                "post_cli.load_plugin_settings", return_value=None
            ):
                post_cli.send(self.state, MAIN, SITE, dict(self.entry, operation=operation), True,
                              "extract", self.account, None, operation=operation)
                run.assert_called_once()
                self.assertIsInstance(run.call_args.args[1].__self__, cls)

    def test_media_refused(self):
        for operation, cls in (("post", sky.BlueskyPostSession), ("reply", sky.BlueskyReplySession)):
            with self.assertRaisesRegex(ValueError, "Media attachments"):
                cls(self.state, self.page, SITE, self.entry, ["photo.png"], True, "extract",
                    self.account, None, config=SITE[operation])
            with self.assertRaisesRegex(ValueError, "Media attachments"):
                self.session(cls, operation).dispatch("attach_file")
            entry = dict(self.entry, operation=operation, media=["photo.png"], media_hashes=["hash"])
            with patch.dict(os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")), \
                    patch("post_cli.media_files", return_value=[Path("photo.png")]), \
                    patch("post_cli.media_hashes", return_value=["hash"]), \
                    patch("post_cli.posting_page", return_value=nullcontext(self.page)), \
                    patch("post_cli.load_plugin_settings", return_value=None), \
                    patch("post_cli.run_plugin") as plugin:
                with self.assertRaisesRegex(RuntimeError, "Media attachments"):
                    post_cli.send(self.state, MAIN, SITE, entry, False, "extract",
                                  self.account, None, operation=operation)
                plugin.assert_not_called()
                self.state.reserve.assert_not_called()

    def test_thread(self):
        reaction = self.action("reaction", "liked")
        self.assertIsInstance(reaction, sky.BlueskyReactionSession)
        self.page.url = URL
        reaction.verify_target()
        reaction.state_locator("liked")
        self.page.locator.assert_called_once_with('[data-testid^="postThreadItem-by-"]')
        self.page.locator.return_value.nth.assert_called_once_with(2)
        self.page.url = PROFILE
        with self.assertRaises(TargetUnavailable):
            reaction.verify_target()
        self.page.url = URL
        self.thread[0]["handle"] = "other"
        with self.assertRaises(TargetUnavailable):
            reaction.verify_target()

    def test_missing_or_ambiguous_focus(self):
        self.page.url = URL
        for session in (self.action("reaction", "liked"), self.session(sky.BlueskyReplySession, "reply")):
            for self.thread in ([], [{"index": 0, "handle": AUTHOR}, {"index": 1, "handle": "other"}]):
                with self.assertRaises(TargetUnavailable):
                    session.verify_target()
                with self.assertRaises(ValueError):
                    session._target_article()

    @unittest.skipUnless(shutil.which("node"), "JavaScript test requires Node.js")
    def test_thread_candidates(self):
        script = r"""
            const location = {origin: 'https://bsky.app'};
            const item = (id, innerText) => ({
                dataset: {testid: 'postThreadItem-by-me'}, innerText,
                querySelectorAll: selector => selector.startsWith('a') && id
                    ? [{origin: location.origin, pathname: '/profile/me/post/' + id}] : []
            });
            const stamp = '12:23   PM · Dec 13, 2026';
            const items = [item('ancestor', 'prefix ' + stamp), item(null, 'hello\n' + stamp),
                           item('reply', '1h')];
            const document = {querySelectorAll: () => items};
            const ids = () => candidates({account: 'me', thread: true}).map(p => p.id);
            const results = [ids(), post().dateText];
            items[1] = item('focus', 'Dec 13, 2026 at 12:23 PM');
            results.push(ids());
            items[0].innerText = stamp;
            results.push(ids());
            items[0].innerText = items[1].innerText = '1h';
            results.push(ids());
            console.log(JSON.stringify(results));
        """
        code = f"const candidates = {sky._CANDIDATES}; const post = {sky._POST};" + script
        result = subprocess.check_output(["node", "-e", code], text=True)
        self.assertEqual(json.loads(result), [["reply"], "12:23 PM · Dec 13, 2026", ["reply"], [], []])

    def test_follow(self):
        follow = self.action("follow", "following")
        self.assertIsInstance(follow, sky.BlueskyFollowSession)
        button = Mock()
        button.get_attribute.return_value = "Follow " + AUTHOR.upper()
        groups = {selector: Mock() for selector in SITE["follow"]["selectors"].values()}
        self.page.locator.side_effect = groups.__getitem__
        for group in groups.values():
            group.element_handles.return_value = []
        self.assertIsNone(follow._state_button())
        for name, selector in SITE["follow"]["selectors"].items():
            handles = groups[selector].element_handles
            handles.return_value = [button]
            self.assertEqual(follow._state_button(), (name, button))
            self.assertEqual(follow._read_once(), name)
            self.assertIs(follow._toggle(name), button)
            follow.verify_target()
            handles.return_value = []
        handles.return_value = [button, button]
        with self.assertRaises(TargetUnavailable):
            follow._state_button()
        button.get_attribute.return_value = "Follow someone.else"
        self.assertIsNone(follow._state_button())
        button.get_attribute.return_value = None
        handles.return_value = [button]
        for self.page.url in (URL, PROFILE.replace("/profile/", "/"), PROFILE + "x"):
            with self.assertRaises(TargetUnavailable):
                follow.verify_target()
        follow.entry["target_account"] = ACCOUNT["account_id"]
        for label in ("Follow malice.bsky.social", None):
            button.get_attribute.return_value = label
            self.assertIsNone(follow._read_once())
            with self.assertRaises(TargetUnavailable):
                follow._toggle(name)
        with self.assertRaisesRegex(TargetUnavailable, "yourself"):
            follow.verify_target()

    def test_profile(self):
        session = self.session()
        self.assertEqual(session.extract_profile(),
                         {"status_id": "4def", "status_url": self.items[0]["url"]})
        self.assertIsNone(session.extract_profile({"4def"}))
        for field, value in (("author", AUTHOR), ("time", "2026-12-13T12:34:00Z"), ("text", "other")):
            with patch.dict(self.post, {field: value}):
                self.assertIsNone(session.extract_profile())
        self.items.clear()
        with self.assertRaises(ProfileExtractionError):
            session.extract_profile()
        with self.assertRaisesRegex(ValueError, "Media attachments"):
            session.dispatch("attach_file")

    def test_conversation(self):
        session = self.session(sky.BlueskyReplySession, "reply")
        self.assertEqual(session.extract_conversation()["status_id"], "4def")
        self.page.evaluate.assert_any_call(sky._CANDIDATES, {
            "account": ACCOUNT["account_id"], "thread": True})
        self.items[0]["id"] = "3abc"
        self.assertIsNone(session.extract_conversation())

    def test_time_window(self):
        self.assertEqual(sky._POST.count(r"\s+[AP]M"), 2)
        self.assertEqual(sky._POST.count("[A-Za-z]{3,9}"), 2)
        # The quote exclusion must not match the item itself or ancestors
        # (an account handle containing "quote" must not blank the text).
        self.assertIn("excluded === item", sky._BODY_TEXT)
        self.assertIn("!item.contains(excluded)", sky._BODY_TEXT)
        for minute in (20, 21, 23, 33, 34):
            self.assertEqual(sky._in_window(SUBMITTED, f"2026-12-13T12:{minute}:00Z", 10),
                             21 <= minute <= 33)
        for invalid in (None, "invalid", "2026-12-13T12:23:00"):
            self.assertFalse(sky._in_window(SUBMITTED, invalid, 10))
