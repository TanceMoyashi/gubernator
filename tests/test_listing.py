import io
import json
import os
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import listing_cli
from listing_session import ListingSession
from post_state import PostState

PROFILE = {"name": "test", "expected_account": {"service": "example", "account_id": "me"}}
LISTING = {"title": "本", "price": 1200}


class ListingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        config = self.root / "limits.json"
        config.write_bytes((ROOT / "config/rate_limits.json").read_bytes())
        self.state = PostState(self.root, config)
        self.entry = self.state.draft(PROFILE, "説明", [], operation="listing", listing=LISTING)
        self.site = json.loads((ROOT / "local/site_profiles.example.json").read_text())["profiles"][0]
        self.page = MagicMock(url=self.site["listing"]["sell_url"])
        self.page.evaluate.return_value = "me"
        self.values = {}
        self.targets = {}
        for field, selector in self.site["listing"]["selectors"].items():
            target = self.targets[selector] = MagicMock()
            target.count.return_value = 1
            target.input_value.side_effect = lambda key=field: self.values.get(key, "")
            target.fill.side_effect = lambda value, key=field: self.values.update({key: value})
        self.page.locator.side_effect = self.targets.__getitem__
        self.session = ListingSession(self.state, self.page, self.site, self.entry, [],
                                      self.root, self.wait_account)

    @staticmethod
    def wait_account(read):
        return read(), None

    def test_draft(self):
        entry = self.state.entries("test")[0]
        self.assertEqual((entry["operation"], entry["listing_title"], entry["listing_price"],
                          entry["body"], entry["state"]), ("listing", "本", 1200, "説明", "planned"))
        for value in [None, {}, dict(LISTING, title="  ")] + [
                dict(LISTING, price=p) for p in (0, -1, "100", True)]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.state.draft(PROFILE, "説明", [], operation="listing", listing=value)
        del self.state.config["defaults"]["listing"]
        with self.assertRaises(ValueError):
            self.state.draft(PROFILE, "説明", [], operation="listing", listing=LISTING)

    def test_listing_arguments(self):
        with self.assertRaises(ValueError):
            self.state.draft(PROFILE, "post", [], listing=LISTING)
        with self.assertRaisesRegex(ValueError, "description"):
            self.state.draft(PROFILE, " \n ", ["photo.jpg"], operation="listing", listing=LISTING)

    def test_other_operations(self):
        post = self.state.draft(PROFILE, "post", [])
        reply = self.state.draft(PROFILE, "reply", [], operation="reply",
                                 reply_to={"id": "1", "author": "a", "url": "https://example.com/1"})
        self.assertEqual(post["operation"], "post")
        self.assertEqual(reply["reply_to_id"], "1")
        for entry in (post, reply):
            self.assertNotIn("listing_title", entry)

    def test_final_refused_before_state(self):
        before = self.state.ledger.read_bytes()
        args = Namespace(action="send", dry_run=False, id=self.entry["id"])
        with patch.object(listing_cli, "PostState") as state, self.assertRaisesRegex(ValueError, "dry-run"):
            listing_cli.run_listing(args, PROFILE, None, None, None)
        state.assert_not_called()
        self.assertEqual(self.state.ledger.read_bytes(), before)

    def test_dispatch(self):
        dispatch = self.session.dispatch
        for method in ("submit", "other"):
            with self.assertRaisesRegex(ValueError, "Unknown primitive"):
                dispatch(method)
        for field in ("title", "description", "price"):
            dispatch("fill_field", field=field, value="ignored")
        self.assertEqual(self.values, {"title": "本", "description": "説明", "price": "1200"})
        self.values["price"] = "¥1,200"
        self.assertTrue(dispatch("verify_form")["ok"])
        self.values["title"] = "別"
        with self.assertRaises(ValueError):
            dispatch("fill_field", field="title")
        self.assertFalse(dispatch("verify_form")["ok"])
        self.assertFalse(self.session.verified)

    def test_price_formats(self):
        self.values.update(title="本", description="説明")
        valid = ("¥1,200", "1,200円", "1200")
        for price in valid + ("-1200", "12.00", "１２００", "foo12bar00", "12,00"):
            with self.subTest(price=price):
                self.values["price"] = price
                self.assertEqual(self.session.verify_form()["ok"], price in valid)

    def test_description_lines(self):
        self.entry["body"] = "A\n\nB"
        self.values.update(title="本", price="1200")
        for value in ("A B", "A\n\nB", " A\n\nB ", "A\r\n\rB"):
            with self.subTest(value=value):
                self.values["description"] = value
                self.assertEqual(self.session.verify_form()["ok"], value != "A B")

    def test_media_count(self):
        self.values.update(title="本", description="説明", price="1200")
        self.session.paths = [self.root / "photo.jpg"]
        media = self.targets[self.site["listing"]["selectors"]["media"]]
        media.evaluate.side_effect = [0, 1]
        self.assertFalse(self.session.verify_form()["fields"]["media"]["ok"])
        self.assertTrue(self.session.verify_form()["ok"])

    def test_sample_dry_run(self):
        args = Namespace(action="send", dry_run=True, id=self.entry["id"])
        with (patch.object(listing_cli, "PostState", return_value=self.state),
              patch.object(listing_cli, "posting_page") as open_page,
              patch.dict(os.environ, TABCTL_PLUGIN_DIR=str(ROOT / "local")),
              redirect_stdout(io.StringIO())):
            open_page.return_value.__enter__.return_value = self.page
            listing_cli.run_listing(args, PROFILE, lambda: [self.site], self.wait_account, self.root)
        entry = self.state.entries("test")[0]
        self.assertEqual(entry["state"], "planned")
        self.assertEqual(entry["history"][-1]["note"], "dry_run")
        self.assertIsNone(entry["submitted_at"])
        self.page.goto.assert_called_once()
        self.page.screenshot.assert_called_once()
