import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import amazon_search as amazon
import tabctl


ASIN = "B012345678"
URL = "https://www.amazon.co.jp/dp/" + ASIN
RAW = {"asin": ASIN, "title": "  商品  A ", "price_raw": " ￥1,234 ",
       "rating_raw": "5つ星のうち4.6", "reviews_raw": "(1,234)",
       "sponsored": True, "url": URL}


class NormalizeTests(unittest.TestCase):
    def test_price(self):
        for price in ("￥1,234", "¥ 1,234", "1,234円", "1,234", "￥1,234 - ￥2,000"):
            self.assertEqual(amazon.parse_price_jpy(price), 1234)

    def test_rating_and_count(self):
        for rating in ("5つ星のうち4.6", "4.6 out of 5 stars"):
            self.assertEqual(amazon.parse_rating(rating), 4.6)
        self.assertEqual(amazon.parse_count("1,234"), 1234)
        self.assertEqual(amazon.parse_count("(123)"), 123)
        for parse in (amazon.parse_price_jpy, amazon.parse_count, amazon.parse_rating):
            for raw in (None, "", "不明"):
                self.assertIsNone(parse(raw))

    def test_asin(self):
        for value in (ASIN, URL + "?x=1", URL + "/ref=test", "http://amazon.com/dp/" + ASIN,
                      "https://www.amazon.co.jp/gp/product/" + ASIN + "#reviews"):
            self.assertEqual(amazon.extract_asin(value), ASIN)
        for value in ("", "abc", ASIN + "X", URL + "X", "/dp/123456789!",
                      "https://example.com/dp/" + ASIN, "garbage/dp/" + ASIN,
                      "https://fakeamazon.com/dp/" + ASIN, "ftp://amazon.co.jp/dp/" + ASIN):
            with self.assertRaises(ValueError):
                amazon.extract_asin(value)

    def test_challenge_js(self):
        self.assertIn("location.pathname", amazon.CHALLENGE_JS)
        self.assertNotIn("location.href", amazon.CHALLENGE_JS)
        self.assertIn("ロボットではありません", amazon.CHALLENGE_JS)

    def test_detail_js(self):
        self.assertIn('[￥¥]', amazon.DETAIL_JS)
        self.assertIn('円', amazon.DETAIL_JS)

    def test_url(self):
        self.assertEqual(amazon.build_search_url("本 a+b&c"),
                         "https://www.amazon.co.jp/s?k=%E6%9C%AC+a%2Bb%26c")

    def test_search_shape(self):
        rows = [{}, {"asin": ""}, RAW, dict(RAW, title="重複"),
                {"asin": "B123456789"}, {"asin": "B234567890"}]
        items = amazon.shape_search_results(rows, 2)
        self.assertEqual([i["rank"] for i in items], [1, 2])
        self.assertEqual(items[0], {"rank": 1, "asin": ASIN, "title": "商品 A",
                                    "price_jpy": 1234, "price_display": "￥1,234",
                                    "rating": 4.6, "reviews": 1234,
                                    "sponsored": True, "url": URL})
        self.assertEqual(items[1]["asin"], "B123456789")
        self.assertIsNone(items[1]["price_display"])

    def test_detail_shape(self):
        item = amazon.shape_detail(dict(RAW, availability_raw="在庫あり。"), ASIN, URL)
        self.assertEqual(item, {"asin": ASIN, "title": "商品 A", "price_jpy": 1234,
                                "price_display": "￥1,234", "availability": "在庫あり",
                                "rating": 4.6, "reviews": 1234, "url": URL})
        self.assertEqual(amazon.shape_detail({}, ASIN, URL)["availability"], "不明")

    def test_out_of_stock(self):
        for stock in ("在庫切れ", "現在在庫切れです。"):
            item = amazon.shape_detail(dict(RAW, availability_raw=stock), ASIN, URL)
            self.assertEqual(item["availability"], "在庫切れ")
            self.assertIsNone(item["price_jpy"])
            self.assertIsNone(item["price_display"])


class CommandTests(unittest.TestCase):
    def setUp(self):
        session = patch.object(amazon, "posting_page")
        self.session = session.start()
        self.addCleanup(session.stop)
        self.page = self.session.return_value.__enter__.return_value
        self.page.goto.return_value.status = 200
        wait = patch.object(amazon, "_wait_for_results", return_value=True)
        self.wait = wait.start()
        self.addCleanup(wait.stop)

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["tabctl", *args]), redirect_stdout(out), \
                redirect_stderr(err), patch.object(tabctl, "load_browser_profiles",
                                                  return_value=[{"name": "test"}]):
            code = tabctl.main()
        return code, out.getvalue(), err.getvalue()

    def test_limit_validation(self):
        for limit in ("0", "49"):
            with self.assertRaises(SystemExit) as raised:
                self.invoke("asearch", "本", "--limit", limit)
            self.assertEqual(raised.exception.code, 2)
        self.session.assert_not_called()

    def test_search(self):
        rows = [dict(RAW, asin=f"B{i:09d}") for i in range(11)]
        self.page.evaluate.side_effect = [False, {"items": rows, "no_results": False}]
        code, out, err = self.invoke("asearch", "本", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), {"profile": "test", "query": "本", "count": 10,
                                           "items": amazon.shape_search_results(rows, 10)})
        self.page.goto.assert_called_once()
        self.session.return_value.__exit__.assert_called_once()

    def test_timeout_zero_results(self):
        self.wait.return_value = False
        self.page.evaluate.side_effect = [False, {"items": [], "no_results": True}]
        code, out, _ = self.invoke("asearch", "本", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["items"], [])

    def test_search_missing_all_asins(self):
        rows = [{}, {"asin": ""}, {"asin": "  "}, {"asin": None}]
        self.page.evaluate.side_effect = [False, {"items": rows, "no_results": False}]
        code, out, err = self.invoke("asearch", "本", "--json")
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(json.loads(out)["error"], "challenge_or_error_page")

    def test_unrecognized_page(self):
        self.wait.return_value = False
        self.page.evaluate.side_effect = [False, {"items": [], "no_results": False}]
        code, out, err = self.invoke("asearch", "本")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("challenge_or_error_page", err)

    def test_challenge(self):
        self.page.evaluate.return_value = True
        code, out, err = self.invoke("adetail", ASIN, "--json")
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(json.loads(out)["error"], "challenge_or_error_page")
        self.page.evaluate.assert_called_once_with(amazon.CHALLENGE_JS)
        self.page.goto.assert_called_once()
        self.session.return_value.__exit__.assert_called_once()

    def test_detail(self):
        self.page.evaluate.side_effect = [False, RAW]
        code, out, _ = self.invoke("adetail", URL + "?ref=test")
        self.assertEqual(code, 0)
        self.assertIn("￥1,234", out)
        self.assertEqual(self.page.goto.call_args.args[0], URL)
        self.wait.assert_not_called()

    def test_bad_asin(self):
        self.assertEqual(self.invoke("adetail", "bad")[0], 1)
        self.session.assert_not_called()
