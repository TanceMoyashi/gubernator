import hashlib
import io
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

import tabctl
from plugin_settings import SettingsRefused, load_plugin_settings, plugin_subset, settings_root
from post_cli import PostingSession, SessionExpired, reconcile, run_plugin, send
from post_state import PostState

PROFILE = {"name": "test", "expected_account": {"service": "example", "account_id": "alice"}}


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "example"
        self.folder.mkdir(mode=0o700)
        self.path = self.folder / "test.json"
        self.enterContext(patch.dict(os.environ, TABCTL_PLUGIN_SETTINGS=str(self.root),
                                     TABCTL_PLUGIN_DIR=str(ROOT / "local")))

    def write(self, **fields):
        self.path.write_text(json.dumps({"account_id": "alice", **fields}))
        self.path.chmod(0o600)


class SettingsTest(Fixture):
    def test_optional(self):
        self.assertEqual(settings_root(), self.root)
        self.assertIsNone(load_plugin_settings({}))
        self.assertIsNone(load_plugin_settings(PROFILE))
        self.assertIsNone(load_plugin_settings(PROFILE, self.root / "absent"))
        del os.environ["TABCTL_PLUGIN_SETTINGS"]
        self.assertEqual(settings_root(), Path.home() / "local/plugin_settings")

    def test_blank_settings_root(self):
        for value in ("", "  \t"):
            with self.subTest(value=value), patch.dict(os.environ, TABCTL_PLUGIN_SETTINGS=value):
                self.assertEqual(settings_root(), Path.home() / "local/plugin_settings")

    def test_plugin_environment(self):
        path = self.root / "env.py"
        path.write_text("import os, sys\ninput()\nsys.exit(int('TABCTL_PLUGIN_SETTINGS' in os.environ))\n")
        run_plugin(path, Mock(), {})
        self.assertEqual(settings_root(), self.root)

    def test_forbidden_key_variants(self):
        for key in (" API-KEY ", "auth_token", "session-cookie", " User_PassWord ", "x-secret-y"):
            for fields in ({key: "private-value"}, {"flow": {key: "private-value"}},
                           {"flow": {"nested": [{key: "private-value"}]}}):
                self.write(**fields)
                with self.subTest(key=key, fields=fields), self.assertRaisesRegex(SettingsRefused, "Forbidden") as exc:
                    load_plugin_settings(PROFILE)
                self.assertNotIn("private-value", str(exc.exception))

    def test_components(self):
        for bad in ("", ".", "..", "/abs", "x/y", "x\\y", "x\0y", None):
            for profile in (dict(PROFILE, name=bad), dict(PROFILE, expected_account={"service": bad})):
                with self.subTest(profile=profile), self.assertRaises(SettingsRefused):
                    load_plugin_settings(profile)

    def test_permissions_before_read(self):
        self.write()
        for path in (self.root, self.folder, self.path):
            mode = path.stat().st_mode
            path.chmod(mode | 0o040)
            with patch("plugin_settings.os.fdopen") as reader, self.assertRaises(SettingsRefused) as exc:
                load_plugin_settings(PROFILE)
            reader.assert_not_called()
            self.assertIn(str(path), str(exc.exception))
            self.assertIn("0600" if path == self.path else "0700", str(exc.exception))
            path.chmod(mode)

    def test_owner(self):
        self.write()
        with patch("plugin_settings.os.geteuid", return_value=-1), self.assertRaises(SettingsRefused):
            load_plugin_settings(PROFILE)

    def test_nonregular_and_symlink(self):
        self.path.mkdir(mode=0o700)
        with self.assertRaises(SettingsRefused):
            load_plugin_settings(PROFILE)
        self.path.rmdir()
        self.path.symlink_to(self.root / "elsewhere")
        with self.assertRaises(SettingsRefused):
            load_plugin_settings(PROFILE)

    def test_digest_and_subset(self):
        fields = dict(login_method={"type": "oauth", "provider": "example"}, credential_ref="alias",
                      flow={"limit": 4, "flag": True, "other": None, "label": "ok"})
        self.write(**fields, session={"expired_check": "login"})
        data = load_plugin_settings(PROFILE)
        self.assertEqual(data["sha256"], hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertEqual((data["profile"], data["service"]), ("test", "example"))
        self.assertEqual(plugin_subset(data), fields)
        self.assertEqual(plugin_subset(None), {})

    def test_invalid_json_and_missing_account(self):
        self.write()
        for raw in (b'{', b'[]', b'{}', b'\xff', b'{"account_id":"alice","account_id":"alice"}'):
            self.path.write_bytes(raw)
            with self.subTest(raw=raw), self.assertRaises(SettingsRefused):
                load_plugin_settings(PROFILE)

    def test_invalid_fields(self):
        for key, values in {
            "account_id": ["wrong", "", 1], "unknown": [True], "credential_ref": ["", None],
            "login_method": [None, {}, {"type": ""}, {"type": "a", "provider": 1}, {"type": "a", "x": 1}],
            "session": [[], {"bad": 1}, {"expired_check": ""}],
            "flow": [None, {"x": {}}, {"x": []}, {"x": float("inf")}],
        }.items():
            for value in values:
                self.write(**{key: value})
                with self.subTest(key=key, value=value), self.assertRaises(SettingsRefused):
                    load_plugin_settings(PROFILE)

    def test_forbidden_keys(self):
        for key in ("password passwd pwd token access_token refresh_token api_key apikey secret "
                    "client_secret cookie cookies totp seed backup_code backup_codes authorization private_key").split():
            self.write(flow={key.upper(): "private-value"})
            with self.subTest(key=key), self.assertRaises(SettingsRefused) as exc:
                load_plugin_settings(PROFILE)
            self.assertNotIn("private-value", str(exc.exception))
        self.write(flow={"nested": [{"ToKeN": 1}]})
        with self.assertRaisesRegex(SettingsRefused, "Forbidden"):
            load_plugin_settings(PROFILE)


class TabctlSettingsTest(Fixture):
    def setUp(self):
        super().setUp()
        self.config = self.root / "sites.json"
        self.enterContext(patch.object(tabctl, "LOCAL_CONFIG", self.config))
        self.stderr = self.enterContext(patch("sys.stderr", new_callable=io.StringIO))
        self.page = Mock(url="https://example.test/")
        self.site = {"match": "example.test", "account_check": {"service": "example", "js": "account"},
                     "session_checks": {"login": "expired"}}
        self.config.write_text(json.dumps({"profiles": [self.site]}))

    def test_invalid_session_checks(self):
        for checks in (None, [], "login", {"": "js"}, {" ": "js"}, {"login": " "}, {"login": 1}):
            with self.subTest(checks=checks):
                self.config.write_text(json.dumps({"profiles": [{"session_checks": checks}]}))
                with self.assertRaises(ValueError) as exc:
                    tabctl.load_profiles()
                self.assertIn(str(self.config), str(exc.exception))
                self.assertIn("session_checks", str(exc.exception))

    def test_expired(self):
        self.write(session={"expired_check": "login"})
        self.page.evaluate.return_value = True
        self.assertFalse(tabctl.check_account(self.page, PROFILE))
        self.page.evaluate.assert_called_once_with("expired")
        self.assertIn("セッション切れ", self.stderr.getvalue())
        self.assertIn("手動", self.stderr.getvalue())

    def test_active_session(self):
        self.write(session={"expired_check": "login"})
        for actual in ("alice", "bob"):
            with self.subTest(actual=actual):
                self.page.evaluate.reset_mock()
                self.page.evaluate.side_effect = [False, actual, False]
                self.assertEqual(tabctl.check_account(self.page, PROFILE), actual == "alice")
                calls = [call("expired"), call("account")]
                if actual != "alice":
                    calls.append(call("expired"))
                self.assertEqual(self.page.evaluate.call_args_list, calls)

    def test_delayed_expiration(self):
        self.write(session={"expired_check": "login"})
        self.page.evaluate.side_effect = [False, "bob", True]
        self.assertFalse(tabctl.check_account(self.page, PROFILE))
        self.assertIn("セッション切れ", self.stderr.getvalue())
        self.assertNotIn("アカウント照合失敗", self.stderr.getvalue())

    def test_missing_check_hides_reference(self):
        self.write(session={"expired_check": "private-reference"})
        self.assertFalse(tabctl.check_account(self.page, PROFILE))
        self.assertNotIn("private-reference", self.stderr.getvalue())

    def test_without_settings(self):
        self.page.evaluate.return_value = "alice"
        self.assertTrue(tabctl.check_account(self.page, PROFILE))
        self.page.evaluate.assert_called_once_with("account")

    def test_session_evaluation_error(self):
        self.write(session={"expired_check": "login"})
        self.page.evaluate.side_effect = [RuntimeError(), "alice"]
        self.assertTrue(tabctl.check_account(self.page, PROFILE))
        self.assertEqual(self.page.evaluate.call_args_list, [call("expired"), call("account")])

    def test_missing_check(self):
        self.write(session={"expired_check": "unknown"})
        self.assertFalse(tabctl.check_account(self.page, PROFILE))
        self.page.evaluate.assert_not_called()
        self.assertIn("session_checks", self.stderr.getvalue())

    def test_refused_settings(self):
        self.write(account_id="wrong")
        self.assertFalse(tabctl.check_account(self.page, PROFILE))
        self.page.evaluate.assert_not_called()
        self.assertIn("拒否", self.stderr.getvalue())


class PostingSettingsTest(Fixture):
    def setUp(self):
        super().setUp()
        self.write(session={"expired_check": "login"}, flow={"label": "private-value"})
        self.state = PostState(self.root / "state", ROOT / "config/rate_limits.json")
        self.entry = self.state.draft(PROFILE, "body", [])
        self.page = Mock(url="https://example.test/")
        keys = ("composer", "body", "submit", "close", "profile_link")
        self.site = {"session_checks": {"login": "check"}, "post": {
            "plugin": "example_post.py", "home_url": self.page.url, "selectors": {k: k for k in keys}}}
        self.browser = self.enterContext(patch("post_cli.posting_page", return_value=nullcontext(self.page)))
        self.wait = Mock(return_value=("alice", "ok"))

    def send(self, dry=True):
        return send(self.state, PROFILE, self.site, self.entry, dry, "extract", self.wait, self.root)

    def test_initial_and_audit(self):
        self.page.evaluate.return_value = False

        def plugin(path, dispatch, initial):
            self.assertEqual(initial["settings"], {"flow": {"label": "private-value"}})
            dispatch.__self__.reached = dispatch.__self__.cleaned = True

        with patch("post_cli.run_plugin", plugin):
            result = self.send()
        self.assertEqual(result["history"][1]["note"], "settings_used")
        self.assertEqual(result["settings_service"], "example")
        self.assertEqual(result["settings_sha256"], hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertNotIn("private-value", self.state.ledger.read_text())

    def test_mismatch_before_browser(self):
        self.write(account_id="wrong")
        with self.assertRaises(SettingsRefused):
            self.send(False)
        self.browser.assert_not_called()
        self.assertEqual(self.state.entries("test"), [self.entry])

    def test_missing_check(self):
        del self.site["session_checks"]
        with self.assertRaises(SettingsRefused):
            self.send()
        self.wait.assert_not_called()
        self.assertFalse(self.state.halted.exists())

    def assert_expired(self, expected):
        result, = self.state.entries("test")
        self.assertEqual((result["state"], result["note"]), (expected, "session_expired"))
        self.assertTrue(json.loads(self.state.halted.read_text())["halted"])
        self.page.screenshot.assert_not_called()
        self.assertNotIn("private-value", self.state.ledger.read_text())

    def test_expired_before_reserve(self):
        self.page.evaluate.return_value = True
        with patch("sys.stderr") as stderr, self.assertRaises(SessionExpired):
            self.send(False)
        self.wait.assert_not_called()
        self.assertIn("test", str(stderr.write.call_args_list))
        self.assert_expired("planned")

    def test_expired_in_submit_gate(self):
        self.page.evaluate.side_effect = [False, False, True]
        with patch("post_cli.run_plugin", lambda path, dispatch, initial: dispatch("submit")), \
                self.assertRaises(SessionExpired):
            self.send(False)
        self.page.locator.return_value.first.click.assert_not_called()
        self.assert_expired("needs_human")

    def test_expired_reconcile(self):
        entry = self.state.reserve(self.entry["id"])
        self.page.evaluate.return_value = True
        with self.assertRaises(SessionExpired):
            reconcile(self.state, PROFILE, self.site, [entry], "extract", self.wait, self.root)
        self.assert_expired("needs_human")

    def test_expired_rpc_stops_plugin(self):
        self.page.evaluate.side_effect = [False, False, True]
        self.site["post"]["plugin"] = "test_rpc.py"
        (self.root / "test_rpc.py").write_text(
            'input()\nprint(\'{"method":"submit"}\')\nprint(\'{"method":"screenshot"}\')\n')
        with patch.dict(os.environ, TABCTL_PLUGIN_DIR=str(self.root)), self.assertRaises(SessionExpired):
            self.send(False)
        self.assert_expired("needs_human")

    def test_terminal_state_preserved(self):
        self.state.reserve(self.entry["id"])
        self.state.transition(self.entry["id"], "confirmed", "confirmed", status_id="123")
        result = self.state.record_session_expired(self.entry["id"])
        self.assertEqual((result["state"], result["note"]), ("confirmed", "session_expired"))
        self.assertEqual(result["status_id"], "123")

    def session(self):
        return PostingSession(self.state, self.page, self.site, self.entry, [], True, "extract",
                              self.wait, self.root, settings=load_plugin_settings(PROFILE))

    def test_expired_after_mismatch(self):
        self.wait.return_value = ("bob", "wrong")
        self.page.evaluate.side_effect = [False, True]
        with self.assertRaises(SessionExpired):
            self.session().verify_account()

    def test_expired_after_wait_error(self):
        self.wait.side_effect = RuntimeError()
        self.page.evaluate.side_effect = [False, True]
        with self.assertRaises(SessionExpired):
            self.session().verify_account()

    def test_expired_after_redirect(self):
        self.page.goto.side_effect = lambda *args, **kwargs: setattr(self.page, "url", "https://login.test/")
        self.page.evaluate.return_value = True
        with self.assertRaises(SessionExpired):
            self.session().open_home()
        self.wait.assert_not_called()

    def test_session_error_allows_verification(self):
        self.page.evaluate.side_effect = RuntimeError()
        self.session().open_home()
        self.wait.assert_called_once()

    def test_send_missing_check_before_audit(self):
        self.site["session_checks"] = {}
        before = self.state.ledger.read_bytes()
        with self.assertRaises(SettingsRefused):
            self.send(False)
        self.browser.assert_not_called()
        self.assertEqual(self.state.ledger.read_bytes(), before)

    def test_reconcile_missing_check_before_audit(self):
        entry = self.state.reserve(self.entry["id"])
        self.site["session_checks"] = {}
        before = self.state.ledger.read_bytes()
        with self.assertRaises(SettingsRefused):
            reconcile(self.state, PROFILE, self.site, [entry], "extract", self.wait, self.root)
        self.browser.assert_not_called()
        self.assertEqual(self.state.ledger.read_bytes(), before)
