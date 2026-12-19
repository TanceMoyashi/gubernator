import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import market_search as market
import tabctl


class MarketTests(unittest.TestCase):
    def test_urls_and_prices(self):
        for service, prefix in (("mercari", "https://jp.mercari.com/search?keyword="),
                                ("yahoo", "https://auctions.yahoo.co.jp/search/search?p=")):
            self.assertEqual(market.build_search_url(service, "本 &"), prefix + "%E6%9C%AC+%26")
        for price in ("¥1,200", "￥1,200〜￥2,000", "1,200円"):
            self.assertEqual(market.parse_price_jpy(price), 1200)
        self.assertIsNone(market.parse_price_jpy("不明"))

    def test_mercari_price(self):
        self.assertIn(r"[¥￥]\s*\d", market.MERCARI_JS)
        card = {"href": "/item/m1", "price_raw": "第3巻 ¥ 1,200"}
        self.assertEqual(market.shape_mercari_results([card], 1)[0]["price_jpy"], 1200)

    def test_mercari(self):
        raw = [{"href": "/item/bad"}, {"href": "/item/m12?q=x", "sold": True},
               {"href": "/item/m12"}, {"href": "/item/m34"}, {"href": "/item/m56"}]
        items = market.shape_mercari_results(raw, 2)
        self.assertEqual([(i["id"], i["rank"], i["sold"]) for i in items],
                         [("m12", 1, True), ("m34", 2, False)])
        self.assertEqual(items[0]["url"], "https://jp.mercari.com/item/m12")

    def test_yahoo(self):
        card = {"href": "/auction/aB1", "title": " 商品 ",
                "text": "商品\n\n現在\n1,200円\n\n送料込み\n\n12\n\n1日",
                "thumbnail": None}
        item, = market.shape_yahoo_results([card, card, {}], 10)
        self.assertEqual((item["id"], item["price_jpy"], item["bids"], item["time_left"],
                          item["seller"]), ("aB1", 1200, 12, "1日", None))

    def test_yahoo_buyout_is_not_current_price(self):
        card = {"href": "/auction/y987", "title": "パイプ",
                "text": "パイプ\n\n現在\n65,000円\n\n即決\n70,000円\n\n＋送料2,260円\n\n3\n\n1日",
                "thumbnail": None}
        item, = market.shape_yahoo_results([card], 10)
        self.assertEqual((item["price_jpy"], item["bids"]), (65000, 3))

    def test_mercari_title_suffix(self):
        card = {"href": "/item/m12345678901", "title": "X32 ミキサーのサムネイル",
                "price_raw": "¥10,000", "sold": False, "thumbnail": None}
        item, = market.shape_mercari_results([card], 5)
        self.assertEqual(item["title"], "X32 ミキサー")

    def test_challenge(self):
        for token in ("captcha", "form[action", "location.pathname"):
            self.assertIn(token, market.CHALLENGE_JS)
        self.assertNotIn("location.href", market.CHALLENGE_JS)
        for token in ("ロボットではありません", "アクセスが集中しています", "本人確認のお願い", "不正なアクセス"):
            self.assertIn(token, market.CHALLENGE_TEXT_JS)

    @patch.dict(sys.modules, {"playwright.sync_api": unittest.mock.Mock(Error=OSError)})
    def test_browser_error(self):
        with patch.object(market, "_read_page", side_effect=OSError("browser closed")):
            with self.assertRaisesRegex(RuntimeError, "browser closed"):
                market.run_market(unittest.mock.Mock(command="msearch", query="本", limit=1), {})

    @patch.dict(sys.modules, {"playwright.sync_api": unittest.mock.Mock(Error=OSError)})
    def test_commands(self):
        for command, service in (("msearch", "mercari"), ("ysearch", "yahoo")):
            with (patch.object(sys, "argv", ["tabctl", command, "本", "--json"]),
                  patch.object(tabctl, "load_browser_profiles", return_value=[{"name": "test"}]),
                  patch.object(market, "_read_page", return_value=[]) as read,
                  redirect_stdout(io.StringIO()) as out):
                self.assertEqual(tabctl.main(), 0)
                self.assertEqual(json.loads(out.getvalue())["service"], service)
                self.assertEqual(read.call_args.args[-1], 10)
            for limit in ("0", "49"):
                with (patch.object(sys, "argv", ["tabctl", command, "本", "--limit", limit]),
                      redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error):
                    tabctl.main()
                self.assertEqual(error.exception.code, 2)

    def test_scroll_stops_on_stall_and_keeps_earlier_cards(self):
        with (patch.dict(sys.modules, {"playwright.sync_api": unittest.mock.Mock(TimeoutError=TimeoutError)}),
              patch.object(market, "posting_page") as tab):
            page = tab.return_value.__enter__.return_value
            page.goto.return_value = None
            batches = iter(["m1", "m2", "m2"])

            def evaluate(js, *args):
                if js == market.MERCARI_JS:
                    return {"items": [{"href": "/item/" + next(batches)}], "no_results": False}
                return False

            page.evaluate.side_effect = evaluate
            items = market._read_page({}, "mercari", "https://jp.mercari.com", 10)
            self.assertEqual([item["id"] for item in items], ["m1", "m2"])
            self.assertEqual(page.wait_for_timeout.call_count, 2)

    def test_timeout_distinguishes_empty_and_blocked(self):
        with (patch.dict(sys.modules, {"playwright.sync_api": unittest.mock.Mock(TimeoutError=TimeoutError)}),
              patch.object(market, "posting_page") as tab):
            page = tab.return_value.__enter__.return_value
            page.goto.return_value = None
            page.wait_for_selector.side_effect = TimeoutError
            page.evaluate.side_effect = [False, {"items": [], "no_results": True},
                                         False, {"items": [], "no_results": False}, False, True]
            self.assertEqual(market._read_page({}, "yahoo", "url", 10), [])
            for _ in range(2):
                with self.assertRaises(market.ChallengeOrErrorPage):
                    market._read_page({}, "yahoo", "url", 10)
            page.wait_for_timeout.assert_not_called()
