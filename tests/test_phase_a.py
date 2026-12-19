import io
import json
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stderr
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import supervisor
import tabctl
from browser_profiles import load_browser_profiles
from scroll_extract import advance_baseline, baseline_candidate, collect_scroll, load_baselines


class RegistryTest(unittest.TestCase):
    def test_sample_and_missing_registry(self):
        profiles = load_browser_profiles(ROOT / "config" / "profiles.example.json")
        self.assertEqual([(p["name"], p["cdp_port"]) for p in profiles],
                         [("main", 9222), ("dummy", 9225)])
        self.assertIsNone(profiles[1]["expected_account"])
        with tempfile.TemporaryDirectory() as directory:
            fallback = load_browser_profiles(Path(directory) / "missing.json")
        self.assertEqual(fallback[0]["cdp_port"], 9222)
        self.assertIsNone(fallback[0]["expected_account"])

    def test_duplicate_registry_entries_are_rejected(self):
        profiles = load_browser_profiles(ROOT / "config" / "profiles.example.json")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profiles.json"
            path.write_text(json.dumps({"profiles": [profiles[0], profiles[0]]}))
            with self.assertRaises(ValueError):
                load_browser_profiles(path)


    def test_ports_and_registry_keys(self):
        main, extra = load_browser_profiles(ROOT / "config" / "profiles.example.json")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profiles.json"
            for port in (True, "9225", 0, 65536, 5900, 5901, 9222, 9223):
                with self.subTest(port=port), self.assertRaises(ValueError):
                    path.write_text(json.dumps({"profiles": [main, {**extra, "cdp_port": port}]}))
                    load_browser_profiles(path)
            for invalid in (
                {k: v for k, v in extra.items() if k != "expected_account"},
                {**extra, "expected_acount": None},
                {**extra, "user_data_dir": "/home/op/profiles/../scripts"},
            ):
                with self.subTest(profile=invalid), self.assertRaises(ValueError):
                    path.write_text(json.dumps({"profiles": [main, invalid]}))
                    load_browser_profiles(path)
            for invalid in (
                {**extra, "name": "duplicate-port", "user_data_dir": "/home/op/profiles/other"},
                {**extra, "name": "nested", "cdp_port": 9226,
                 "user_data_dir": "/home/op/profiles/dummy/nested"},
            ):
                with self.subTest(profile=invalid), self.assertRaises(ValueError):
                    path.write_text(json.dumps({"profiles": [extra, invalid]}))
                    load_browser_profiles(path)


class AccountTest(unittest.TestCase):
    def setUp(self):
        config = tempfile.TemporaryDirectory()
        self.addCleanup(config.cleanup)
        self.path = Path(config.name) / "site_profiles.json"
        config_patch = patch.object(tabctl, "LOCAL_CONFIG", self.path)
        config_patch.start()
        self.addCleanup(config_patch.stop)
        self.site = {"match": "https://example.test/",
                     "account_check": {"service": "example", "js": "() => 'alice'"}}
        self.path.write_text(json.dumps({"profiles": [self.site]}))
        self.profile = {"name": "main", "expected_account": {
            "service": "example", "account_id": "alice",
        }}
        self.elapsed = 0
        clock_patch = patch.object(tabctl, "time")
        self.clock = clock_patch.start()
        self.addCleanup(clock_patch.stop)
        self.clock.monotonic.side_effect = lambda: self.elapsed
        self.clock.sleep.side_effect = self.advance_time

    def advance_time(self, seconds):
        self.elapsed += seconds

    def test_account_results(self):
        for actual in ("alice", "bob", ""):
            with self.subTest(actual=actual), redirect_stderr(io.StringIO()):
                page = Mock(url="https://example.test/feed")
                page.evaluate.return_value = actual
                self.assertEqual(tabctl.check_account(page, self.profile), actual == "alice")
                page.evaluate.assert_called_once_with(self.site["account_check"]["js"])
        self.clock.sleep.assert_not_called()

        page = Mock(url="https://example.test/feed")
        self.assertTrue(tabctl.check_account(page, {"expected_account": None}))
        page.evaluate.assert_not_called()

    def test_account_waits_for_spa(self):
        page = Mock(url="https://example.test/feed")
        page.evaluate.side_effect = [None, RuntimeError("navigation"), "alice"]
        self.assertTrue(tabctl.check_account(page, self.profile))
        self.assertEqual(page.evaluate.call_count, 3)
        self.assertEqual(self.clock.sleep.call_args_list, [((0.5,), {}), ((0.5,), {})])

    def test_account_timeout_fails_closed(self):
        for error, reason in ((None, "null"), (RuntimeError("evaluation failed"), "RuntimeError")):
            with self.subTest(reason=reason), redirect_stderr(io.StringIO()) as stderr:
                self.elapsed = 0
                self.clock.sleep.reset_mock()
                evaluate = Mock(return_value=None, side_effect=error)
                page = Mock(url="https://example.test/feed", evaluate=evaluate)
                self.assertFalse(tabctl.check_account(page, self.profile))
                self.assertEqual(self.elapsed, 10)
                self.assertEqual(evaluate.call_count, 20)
                self.assertEqual(self.clock.sleep.call_args_list, [((0.5,), {})] * 20)
                self.assertIn(f"取得不能 ({reason})", stderr.getvalue())

    def test_open_checks_requested_and_final_url(self):
        for requested, final in (
            ("https://example.test/feed", "https://login.test/"),
            ("https://login.test/", "https://example.test/feed"),
        ):
            with self.subTest(requested=requested), redirect_stderr(io.StringIO()):
                page = Mock(url="about:blank")
                page.goto.side_effect = lambda *args, **kwargs: setattr(page, "url", final)
                page.evaluate.return_value = "bob"
                browser = Mock(contexts=[Mock(pages=[page])])
                self.assertEqual(tabctl.cmd_open(browser, requested, self.profile), 1)
                page.evaluate.assert_called_once()

    def test_corrupt_site_config_fails_before_cdp(self):
        for content in ("{", "{}", '{"profiles": {}}', '{"profiles": [null]}',
                        '{"profiles": [{"account_check": null}]}',
                        '{"profiles": [{"account_check": {"service": "x", "js": " "}}]}'):
            with self.subTest(content=content), redirect_stderr(io.StringIO()):
                self.path.write_text(content)
                with self.assertRaises(ValueError):
                    tabctl.load_profiles()
                with patch.object(sys, "argv", ["tabctl", "open", "https://example.test/"]), \
                        patch.object(tabctl, "load_browser_profiles", return_value=[self.profile]):
                    self.assertEqual(tabctl.main(), 1)

    def test_missing_config_and_account_only_extraction(self):
        page = Mock(url="https://example.test/feed")
        tabctl.extract_data(page)
        page.evaluate.assert_called_once_with(tabctl.FALLBACK_JS)
        self.path.unlink()
        self.assertEqual(tabctl.load_profiles(), [])

    def test_corrupt_baseline_rejected_even_with_explicit_id(self):
        baseline = self.path.with_name("baseline.json")
        page = Mock(url="https://example.test/feed")
        browser = Mock(contexts=[Mock(pages=[page])])
        for content in ("{", "[]", '{"main:example": 10}'):
            with self.subTest(content=content), patch.object(tabctl, "BASELINE_FILE", baseline):
                baseline.write_text(content)
                with self.assertRaises(ValueError):
                    tabctl.cmd_extract(browser, "", scroll=True, baseline="10")
        page.evaluate.assert_not_called()

    def test_late_baseline_failure_preserves_export(self):
        baseline = self.path.with_name("baseline.json")
        page = Mock(url="https://example.test/feed")
        page.evaluate.return_value = "alice"
        browser = Mock(contexts=[Mock(pages=[page])])
        items = [{"id": "10", "text": "saved"}]
        with (patch.object(tabctl, "BASELINE_FILE", baseline),
              patch.object(tabctl, "collect_scroll", return_value=(items, 0, True, "20")),
              patch.object(tabctl, "advance_baseline", side_effect=ValueError("corrupt")),
              patch.object(tabctl, "save_markdown", return_value=0) as save,
              patch("sys.stdout", new_callable=io.StringIO)):
            self.assertEqual(tabctl.cmd_extract(browser, "", self.profile,
                                               scroll=True, baseline="10"), 1)
        self.assertEqual(save.call_args.args[:2], (page, items))
        self.assertIn("baseline 更新エラー: corrupt", save.call_args.args[2])

    def test_scroll_only_options_require_scroll(self):
        for option, value in (("--baseline", "10"), ("--max-scrolls", "10")):
            with self.subTest(option=option), redirect_stderr(io.StringIO()):
                with patch.object(sys, "argv", ["tabctl", "extract", option, value]):
                    with self.assertRaises(SystemExit) as exc:
                        tabctl.main()
                self.assertEqual(exc.exception.code, 2)

    def test_shot_stays_under_exports(self):
        page = Mock(url="https://example.test/feed")
        browser = Mock(contexts=[Mock(pages=[page])])
        root = self.path.with_name("exports")
        root.mkdir()
        (root / "outside").symlink_to(self.path.parent)
        with patch.object(tabctl, "OUT_DIR", root):
            for path in ("../out.png", str(root.parent / "out.png"), "outside/out.png"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    tabctl.cmd_shot(browser, path, "")
            page.screenshot.assert_not_called()
            with patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(tabctl.cmd_shot(browser, "ok.png", ""), 0)
            page.screenshot.assert_called_once_with(path=root / "ok.png")


class ExtractionTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required to run extraction JavaScript")
    def test_full_url_id_pattern_matches_author(self):
        script = tabctl.build_extract_js({
            "item_selector": "article",
            "text_selector": ".text",
            "id_link_selector": "a",
            "id_pattern": r"^https://example\.test/[^/]+/status/(\d+)",
            "author_selector": ".author",
        })
        harness = """
const link = {href: "https://example.test/alice/status/123"};
const items = ["@Alice", "@Bob"].map(author => ({
    querySelectorAll: () => [],
    querySelector: selector => ({a: link, ".author": {innerText: author}})[selector],
}));
globalThis.document = {querySelectorAll: () => items};
"""
        result = subprocess.run(
            ["node", "-"], input=harness + f"console.log(JSON.stringify(({script})()));",
            capture_output=True, text=True, check=True, timeout=10,
        )
        items = json.loads(result.stdout)
        self.assertEqual(
            [(item["id"], item["author_matches"]) for item in items],
            [("123", True), ("123", False)],
        )


class SupervisorTest(unittest.TestCase):
    def test_existing_browser_keeps_singleton_files(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            lock = path / "SingletonLock"
            lock.symlink_to("host-123")
            profile = {"name": "main", "user_data_dir": directory, "cdp_port": 9222}
            with (patch.object(supervisor, "validate_user_data_dir", return_value=path),
                  patch.object(supervisor, "profile_in_use", return_value=True),
                  patch.object(supervisor.subprocess, "Popen") as launch):
                with self.assertRaisesRegex(OSError, "Waiting for Chromium"):
                    supervisor.start_browser(profile)
            self.assertTrue(lock.is_symlink())
            launch.assert_not_called()

    def test_waits_for_x_socket_and_exits_on_forwarder_failure(self):
        x = Mock()
        x.poll.return_value = None
        cdp = Mock()
        cdp.poll.side_effect = [None, 1]
        others = [Mock() for _ in range(3)]
        for process in others:
            process.poll.return_value = None
        with (patch.object(supervisor, "Path") as path,
              patch.object(supervisor.signal, "signal"),
              patch.object(supervisor, "signal_group"),
              patch.object(supervisor, "default_gateway", return_value="172.17.0.1"),
              patch.object(supervisor.time, "sleep") as sleep,
              patch.object(supervisor.subprocess, "Popen",
                           side_effect=[x, others[0], others[1], cdp, others[2]]) as launch,
              patch.object(supervisor, "start_browser") as start):
            path.return_value.stat.side_effect = [FileNotFoundError, Mock(st_mode=stat.S_IFSOCK)]
            start.return_value.poll.return_value = None
            with self.assertRaisesRegex(OSError, "CDP forwarder exited"):
                supervisor.supervise([{"name": "main"}])
        self.assertEqual(launch.call_count, 5)
        self.assertEqual(sleep.call_args_list[0].args, (0.1,))
        start.assert_called_once_with({"name": "main"})
        x.wait.assert_called()


class ScrollTest(unittest.TestCase):
    def test_candidate_is_numeric_unpinned_and_respects_author(self):
        items = [
            {"id": "99999999999999999999", "pinned": True, "author_matches": True},
            {"id": "101", "author_matches": False},
            {"id": "90", "author_matches": True},
            {"id": "9", "author_matches": True},
        ]
        self.assertEqual(baseline_candidate(items, require_author=True), "90")
        self.assertEqual(baseline_candidate(items, require_author=False), "101")

    def test_pinned_does_not_stop_scroll_and_items_are_deduplicated(self):
        page = Mock()
        page.evaluate.return_value = [1600, 1000]
        pinned = {"id": "1", "text": "pinned", "pinned": True}
        new = {"id": "20", "text": "new", "author_matches": True}
        old = {"id": "10", "text": "old", "author_matches": True}
        repost = {"id": "2", "text": "repost", "author_matches": False}
        no_id = {"text": "no ID"}
        extract = Mock(side_effect=[[pinned, new, no_id, repost], [pinned, new, no_id, old]])
        items, duplicates, complete, candidate = collect_scroll(
            page, extract, max_scrolls=3, baseline="10", require_author=True,
        )
        self.assertTrue(complete)
        self.assertEqual((len(items), duplicates, candidate), (5, 3, "20"))
        page.mouse.move.assert_called_once_with(800, 500)
        page.mouse.wheel.assert_called_once_with(0, 800)
        delay, = page.wait_for_timeout.call_args.args
        self.assertTrue(1200 <= delay <= 2800)

    def test_old_repost_alone_cannot_complete(self):
        page = Mock()
        extract = Mock(return_value=[
            {"id": "20", "text": "new", "author_matches": True},
            {"id": "5", "text": "repost", "author_matches": False},
        ])
        _, _, complete, candidate = collect_scroll(page, extract, 0, "10", True)
        self.assertFalse(complete)
        self.assertEqual(candidate, "20")

    def test_scroll_limit_and_no_new_items_return_partial_results(self):
        page = Mock()
        page.evaluate.return_value = [1600, 1000]
        extract = Mock(return_value=[{"id": "20", "text": "new"}])
        for limit, expected_scrolls in [(0, 0), (10, 1)]:
            with self.subTest(limit=limit):
                page.reset_mock()
                _, _, complete, candidate = collect_scroll(page, extract, limit, "10", False)
                self.assertFalse(complete)
                self.assertEqual(candidate, "20")
                self.assertEqual(page.mouse.wheel.call_count, expected_scrolls)

    def test_checkpoint_updates_preserve_other_keys_and_never_regress(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            path.write_text('{"dummy:example": "7"}')
            self.assertTrue(advance_baseline(path, "main:example", "20", None))
            self.assertFalse(advance_baseline(path, "main:example", "19", "10"))
            self.assertEqual(load_baselines(path), {"dummy:example": "7", "main:example": "20"})


if __name__ == "__main__":
    unittest.main()
