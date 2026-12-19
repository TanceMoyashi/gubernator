import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from account_cli import add_account_parser, run_account


class AccountTest(unittest.TestCase):
    def setUp(self):
        parser = argparse.ArgumentParser()
        add_account_parser(parser.add_subparsers(dest="command"))
        self.args = parser.parse_args(["account"])
        self.profile = dict(cdp_port=9225, expected_accounts=[
            dict(service="x", account_id="me"), dict(service="other", account_id="abc")])
        self.sites = [dict(match="example/", account_check=dict(service="x", js="who()")),
                      dict(match="example/", account_check=dict(service="unknown", js="ignored")),
                      dict(match="example/", service="other")]
        self.api = MagicMock()
        self.connect = self.api.sync_playwright.return_value.__enter__.return_value.chromium.connect_over_cdp
        self.tab = MagicMock(url="https://example/home")
        self.connect.return_value.contexts = [MagicMock(pages=[]), MagicMock(pages=[self.tab])]

    def check(self, actual):
        self.tab.evaluate.return_value = actual
        output = io.StringIO()
        with patch.dict(sys.modules, {"playwright.sync_api": self.api}), redirect_stdout(output):
            code = run_account(self.args, self.profile, lambda: self.sites, lambda f: (f(), "reason"))
        self.assertEqual(code, 0)
        return json.loads(output.getvalue())

    def test_comparison(self):
        for actual, match in [("me", True), ("someone", False), (None, False)]:
            with self.subTest(actual=actual):
                self.assertEqual(self.check(actual), [dict(service="x", expected="me",
                                                           actual=actual, match=match)])
                self.tab.evaluate.assert_called_once_with("who()")
                self.tab.reset_mock()
        self.connect.assert_called_with("http://127.0.0.1:9225")

    def test_no_tab(self):
        self.tab.url = "about:blank"
        self.assertEqual(self.check(None), [dict(service="x", expected="me", actual=None, match=None)])
        self.tab.evaluate.assert_not_called()

    def test_uncheckable(self):
        self.sites.pop(0)
        self.assertEqual(self.check(None), [])
        self.connect.assert_not_called()

    def test_alternate_site_and_legacy_account(self):
        self.profile["expected_account"] = self.profile.pop("expected_accounts")[0]
        self.sites.insert(0, dict(match="absent/", account_check=dict(service="x", js="skip")))
        self.assertEqual(len(self.check("me")), 1)
        self.tab.evaluate.assert_called_once_with("who()")
