import argparse
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import search_cli
import tabctl
from search_cli import (
    build_search_js, build_search_url, collect_search, parse_count,
    resolve_search_site, shape_item, soft_account_check, validate_search_site,
)

SITE = {
    "service": "x",
    "item_selector": "article[data-testid='tweet']",
    "text_selector": "[data-testid='tweetText']",
    "time_selector": "time",
    "id_link_selector": "a[href*='/status/']",
    "id_pattern": "/status/(\\d+)",
    "author_selector": "[data-testid='User-Name']",
    "account_check": {"service": "x", "js": "() => 'alice'"},
    "search": {
        "url_template": "https://x.com/search?q={q}&src=typed_query",
        "live_param": "&f=live",
        "metrics": {"likes": "[data-testid='like']",
                    "reposts": "[data-testid='retweet']",
                    "replies": "[data-testid='reply']"},
    },
}

PROFILE = {"name": "labs", "cdp_port": 9226,
           "expected_account": {"service": "x", "account_id": "alice"}}


def make_item(item_id, **extra):
    return {"id": str(item_id), "text": f"text {item_id}", "time": "", **extra}


class ParseCountTest(unittest.TestCase):
    def test_plain_and_grouped(self):
        self.assertEqual(parse_count("12"), 12)
        self.assertEqual(parse_count("1,234"), 1234)
        self.assertEqual(parse_count(" 42 "), 42)

    def test_suffixed(self):
        self.assertEqual(parse_count("1.2K"), 1200)
        self.assertEqual(parse_count("3.4M"), 3400000)
        self.assertEqual(parse_count("1.2万"), 12000)

    def test_label_fallback(self):
        self.assertEqual(parse_count("", "56 Likes"), 56)
        self.assertEqual(parse_count(None, "2,345 reposts"), 2345)
        self.assertEqual(parse_count("7", "99 Likes"), 7)

    def test_label_ignores_unrelated_numbers(self):
        self.assertEqual(parse_count("", "2024年 56 Likes"), 56)
        self.assertEqual(parse_count("", "3 mentions"), 3)
        self.assertIsNone(parse_count("", "2024年"))
        self.assertIsNone(parse_count("", "2024/01/02"))
        self.assertIsNone(parse_count("", "1,,2 Likes"))
        self.assertIsNone(parse_count("", "-3 Likes"))

    def test_label_pattern_pins_the_metric(self):
        likes = r"([0-9][0-9,.]*\s*[KkMm万]?)\s*(?:Likes?|いいね)"
        self.assertEqual(parse_count("", "56 Likes 2 Replies", label_pattern=likes), 56)
        self.assertIsNone(parse_count("", "2 Replies", label_pattern=likes))
        self.assertIsNone(parse_count("", "2024/01/02", label_pattern=likes))
        self.assertIsNone(parse_count("", "-3 Likes", label_pattern=likes))

    def test_label_ambiguous_or_fragmented_numbers(self):
        self.assertIsNone(parse_count("", "56 Likes 2 Replies"))
        self.assertIsNone(parse_count("", "1e3 Likes"))
        self.assertIsNone(parse_count("", "3-5 Likes"))

    def test_exact_multiplication(self):
        self.assertEqual(parse_count("999999999999999M"), 999999999999999000000)

    def test_malformed_numbers(self):
        self.assertIsNone(parse_count("1,,2"))
        self.assertIsNone(parse_count("12,34"))
        self.assertIsNone(parse_count("1.5"))
        self.assertIsNone(parse_count("9" * 400))

    def test_unparseable(self):
        self.assertIsNone(parse_count(""))
        self.assertIsNone(parse_count(None))
        self.assertIsNone(parse_count("abc"))
        self.assertIsNone(parse_count("", "Like"))


class BuildUrlTest(unittest.TestCase):
    def test_query_is_encoded_and_operators_survive(self):
        url = build_search_url(SITE, "from:alice 告知 テスト")
        self.assertTrue(url.startswith("https://x.com/search?q="))
        self.assertIn("from%3Aalice", url)
        self.assertNotIn(" ", url)
        self.assertNotIn("告知", url)

    def test_live_param(self):
        self.assertTrue(build_search_url(SITE, "x", live=True).endswith("&f=live"))
        self.assertFalse(build_search_url(SITE, "x").endswith("&f=live"))


class BuildJsTest(unittest.TestCase):
    def test_js_carries_selectors_and_metrics(self):
        js = build_search_js(SITE)
        self.assertIn("article[data-testid='tweet']", js)
        self.assertIn("[data-testid='like']", js)
        self.assertIn("[data-testid='retweet']", js)
        self.assertIn("metrics", js)
        self.assertIn("aria-label", js)

    def test_author_comes_from_segment_before_id_match(self):
        js = build_search_js(SITE)
        self.assertIn("match.index", js)
        self.assertIn("slice(0, offset)", js)

    def test_link_choice_uses_author_handle(self):
        js = build_search_js(SITE)
        self.assertIn("parseLink", js)
        self.assertIn("authorHandle", js)
        self.assertIn("belongsToItem", js)
        self.assertIn("firstOwn", js)


class ResolveSiteTest(unittest.TestCase):
    def test_prefers_expected_service(self):
        other = {"service": "example", "search": {"url_template": "https://e/?q={q}"},
                 "account_check": {"service": "example", "js": "() => null"}}
        self.assertIs(resolve_search_site([other, SITE], PROFILE), SITE)
        self.assertIs(resolve_search_site([SITE, other], PROFILE), SITE)

    def test_none_without_search_section(self):
        self.assertIsNone(resolve_search_site([{"service": "x"}], PROFILE))

    def test_no_fallback_to_other_service(self):
        other = {"service": "example", "search": {"url_template": "https://e/?q={q}"},
                 "account_check": {"service": "example", "js": "() => null"}}
        with self.assertRaises(ValueError):
            resolve_search_site([other], PROFILE)

    def test_same_service_duplicates_are_refused(self):
        twin = {**SITE, "match": "x.com/alt"}
        with self.assertRaises(ValueError):
            resolve_search_site([SITE, twin], PROFILE)

    def test_non_dict_search_section_is_an_error(self):
        broken = {"service": "x", "search": ["not-a-dict"]}
        with self.assertRaises(ValueError):
            resolve_search_site([broken], PROFILE)

    def test_ambiguous_without_expected_account(self):
        other = {"service": "example", "search": {"url_template": "https://e/?q={q}"}}
        with self.assertRaises(ValueError):
            resolve_search_site([SITE, other], {"name": "dummy"})
        self.assertIs(resolve_search_site([SITE], {"name": "dummy"}), SITE)


class _Mouse:
    def __init__(self, page):
        self.page = page

    def move(self, x, y):
        pass

    def wheel(self, x, y):
        self.page.wheels += 1


class FakePage:
    def __init__(self):
        self.mouse = _Mouse(self)
        self.wheels = 0

    def evaluate(self, script):
        return [1600, 1000]

    def wait_for_timeout(self, ms):
        pass


def batches_of(*batches):
    queue = list(batches)

    def extract():
        return queue.pop(0) if queue else []

    return extract


class CollectSearchTest(unittest.TestCase):
    def test_limit_stop(self):
        page = FakePage()
        extract = batches_of([make_item(i) for i in range(5)],
                             [make_item(i) for i in range(5, 10)])
        items, duplicates, reason = collect_search(page, extract, limit=7, max_scrolls=10)
        self.assertEqual(len(items), 7)
        self.assertEqual(reason, "limit")

    def test_no_new_items_stop_and_dedupe(self):
        page = FakePage()
        extract = batches_of([make_item(1), make_item(2)],
                             [make_item(2), make_item(1)])
        items, duplicates, reason = collect_search(page, extract, limit=20, max_scrolls=10)
        self.assertEqual([item["id"] for item in items], ["1", "2"])
        self.assertEqual(duplicates, 2)
        self.assertEqual(reason, "no_new_items")

    def test_duplicates_count_adopted_items_only(self):
        page = FakePage()
        extract = batches_of([make_item(1), make_item(2), make_item(2), make_item(1)])
        items, duplicates, reason = collect_search(page, extract, limit=1, max_scrolls=10)
        self.assertEqual(len(items), 1)
        self.assertEqual(duplicates, 1)
        self.assertEqual(reason, "limit")

    def test_max_scrolls_stop(self):
        page = FakePage()
        counter = {"next": 0}

        def extract():
            counter["next"] += 3
            return [make_item(i) for i in range(counter["next"] - 3, counter["next"])]

        items, duplicates, reason = collect_search(page, extract, limit=100, max_scrolls=2)
        self.assertEqual(len(items), 9)
        self.assertEqual(reason, "max_scrolls")
        self.assertEqual(page.wheels, 2)


class SoftAccountCheckTest(unittest.TestCase):
    def _page(self, value):
        page = FakePage()
        page.evaluate = lambda script: value
        return page

    def test_match(self):
        result = soft_account_check(self._page("alice"), PROFILE, SITE,
                                    tabctl.wait_for_account)
        self.assertEqual(result, {"expected": "alice", "actual": "alice", "match": True})

    def test_mismatch_is_reported_not_raised(self):
        result = soft_account_check(self._page("bob"), PROFILE, SITE,
                                    tabctl.wait_for_account)
        self.assertEqual(result["match"], False)
        self.assertEqual(result["actual"], "bob")

    def test_unavailable(self):
        result = soft_account_check(self._page(None), PROFILE, SITE,
                                    lambda evaluate: (None, "取得不能 (null)"))
        self.assertIsNone(result["match"])
        self.assertIsNone(result["actual"])

    def test_no_expected_account(self):
        result = soft_account_check(self._page("alice"), {"name": "dummy"}, SITE,
                                    tabctl.wait_for_account)
        self.assertEqual(result, {"expected": None, "actual": None, "match": None})


class ShapeItemTest(unittest.TestCase):
    def test_metrics_become_integers_or_none(self):
        item = make_item(1, author="alice", author_name="Alice", url="https://x.com/a/1",
                         metrics={"likes": {"text": "1.2K", "label": ""},
                                  "reposts": {"text": "", "label": "3 reposts"},
                                  "replies": None})
        shaped = shape_item(item, ["likes", "reposts", "replies"])
        self.assertEqual(shaped["likes"], 1200)
        self.assertEqual(shaped["reposts"], 3)
        self.assertIsNone(shaped["replies"])
        self.assertEqual(shaped["author"], "alice")

    def test_label_pattern_is_applied_per_metric(self):
        item = make_item(1, metrics={
            "likes": {"text": "", "label": "56 Likes 2 Replies"}})
        shaped = shape_item(item, ["likes"],
                            {"likes": r"([0-9][0-9,.]*)\s*Likes?"})
        self.assertEqual(shaped["likes"], 56)


class ParserTest(unittest.TestCase):
    def test_search_parser_defaults(self):
        parser = argparse.ArgumentParser()
        commands = parser.add_subparsers(dest="command", required=True)
        search_cli.add_search_parser(commands)
        args = parser.parse_args(["search", "hello world"])
        self.assertEqual(args.query, "hello world")
        self.assertEqual(args.limit, 20)
        self.assertEqual(args.max_scrolls, 10)
        self.assertFalse(args.live)


class SearchSiteValidationTest(unittest.TestCase):
    def test_valid_site_passes(self):
        validate_search_site(SITE)

    def test_missing_item_selector(self):
        site = {**SITE, "item_selector": ""}
        with self.assertRaises(ValueError):
            validate_search_site(site)

    def test_template_without_placeholder(self):
        site = {**SITE, "search": {"url_template": "https://x.com/search"}}
        with self.assertRaises(ValueError):
            validate_search_site(site)

    def test_empty_metric_selector(self):
        site = {**SITE, "search": {**SITE["search"], "metrics": {"likes": " "}}}
        with self.assertRaises(ValueError):
            validate_search_site(site)

    def test_reserved_metric_name(self):
        site = {**SITE, "search": {**SITE["search"], "metrics": {"text": "span"}}}
        with self.assertRaises(ValueError):
            validate_search_site(site)

    def test_dict_form_metric(self):
        site = {**SITE, "search": {**SITE["search"], "metrics": {
            "likes": {"selector": "[data-testid='like']",
                      "label_pattern": "([0-9]+) Likes"}}}}
        validate_search_site(site)
        bad = {**SITE, "search": {**SITE["search"], "metrics": {
            "likes": {"selector": "[data-testid='like']", "label_pattern": "(["}}}}
        with self.assertRaises(ValueError):
            validate_search_site(bad)
        groupless = {**SITE, "search": {**SITE["search"], "metrics": {
            "likes": {"selector": "[data-testid='like']", "label_pattern": "Likes"}}}}
        with self.assertRaises(ValueError):
            validate_search_site(groupless)
        missing = {**SITE, "search": {**SITE["search"], "metrics": {
            "likes": {"label_pattern": "([0-9]+)"}}}}
        with self.assertRaises(ValueError):
            validate_search_site(missing)

    def test_broken_search_does_not_break_loader(self):
        # A broken search section on any site must not stop load_profiles:
        # post / reply share the loader and never look at `search`.
        import json
        import tempfile

        data = {"profiles": [{"match": "x.com", "search": {"url_template": "https://x/"}}]}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(data, fh)
            path = Path(fh.name)
        original = tabctl.LOCAL_CONFIG
        tabctl.LOCAL_CONFIG = path
        try:
            self.assertEqual(len(tabctl.load_profiles()), 1)
        finally:
            tabctl.LOCAL_CONFIG = original
            path.unlink()


if __name__ == "__main__":
    unittest.main()
