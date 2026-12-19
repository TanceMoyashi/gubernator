import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import tabctl
from scroll_extract import collect_all, item_key
from slide_driver import _RECT_JS, _SCROLL_JS, ScrollPosition, SlideDriver, slide_settings
from slide_shot import ShotResult, capture_full


def item(item_id, **fields):
    return {"id": item_id, "text": item_id, "time": "", **fields}


class CollectionDriver:
    def __init__(self, batches, positions=None, end=False):
        self.batches = batches
        self.positions = positions
        self.end = end
        self.index = 0

    def collect(self):
        return self.batches[self.index]

    def position(self):
        if self.positions is not None:
            return self.positions[self.index]
        return ScrollPosition(self.index * 8, 100, 10)

    def has_end_marker(self):
        return self.end

    def scroll_batch(self, position):
        self.index += 1


class ExtractTest(unittest.TestCase):
    def collect(self, driver, **options):
        return collect_all(driver, **{
            "stall": 2, "max_scrolls": 4, "max_items": 10,
            "baseline": "10", "require_author": True, **options,
        })

    def test_stall_resets_and_preserves_items_removed_from_dom(self):
        first, second = item("15"), item("12")
        driver = CollectionDriver([[first], [first], [second], [second], [second]])
        items, duplicates, reason, _ = self.collect(driver)
        self.assertEqual((reason, duplicates, driver.index), ("stall", 3, 4))
        self.assertEqual([entry["id"] for entry in items], ["15", "12"])

    def test_new_items_reset_bottom_count(self):
        positions = [ScrollPosition(10, 20, 10)] * 3
        positions.extend([ScrollPosition(10.75, 21, 10), ScrollPosition(10.5, 20, 10)])
        first, second = item("20"), item("21")
        driver = CollectionDriver([[first], [first], [second], [], []], positions)
        self.assertEqual(self.collect(driver)[2], "end")
        self.assertEqual(driver.index, 4)

    def test_quiet_landing_counts_towards_end(self):
        first, last = item("20"), item("21")
        bottom = ScrollPosition(10, 20, 10)
        cases = (
            ([[first, last], [], []], [ScrollPosition(0, 20, 10), bottom, bottom]),
            ([[first], [last], [last], [last]],
             [ScrollPosition(0, 20, 10), ScrollPosition(8, 20, 10), bottom, bottom]),
        )
        for batches, positions in cases:
            with self.subTest(batches=batches):
                driver = CollectionDriver(batches, positions)
                items, _, reason, _ = self.collect(driver)
                self.assertEqual([entry["id"] for entry in items], ["20", "21"])
                self.assertEqual((reason, driver.index), ("end", len(batches) - 1))

    def test_empty_page_reaches_end(self):
        driver = CollectionDriver([[], [], []], [ScrollPosition(0, 8, 10)] * 3)
        self.assertEqual(self.collect(driver), ([], 0, "end", None))
        self.assertEqual(driver.index, 2)

    def test_quiet_batches_away_from_bottom_reach_stall(self):
        driver = CollectionDriver([[], []], [ScrollPosition(0, 20, 10)] * 2)
        self.assertEqual(self.collect(driver)[2], "stall")
        self.assertEqual(driver.index, 1)

    def test_document_growth_resets_bottom_count(self):
        bottom = ScrollPosition(10, 20, 10)
        grown_bottom = ScrollPosition(13, 23, 10)
        driver = CollectionDriver([[]] * 5, [bottom] * 2 + [grown_bottom] * 3)
        self.assertEqual(self.collect(driver)[2], "end")
        self.assertEqual(driver.index, 4)

    def test_item_cap_excludes_uncollected_ids(self):
        for ids in (("40", "30", "20", "10"), ("40", "30", "50", "10")):
            with self.subTest(ids=ids):
                batch = [item(value, author_matches=True) for value in ids]
                items, _, reason, candidate = self.collect(
                    CollectionDriver([batch], end=True), max_items=2)
                self.assertEqual([entry["id"] for entry in items], ["40", "30"])
                self.assertEqual((reason, candidate), ("max_items", "40"))

    def test_duplicates_after_exact_item_cap_preserve_baseline_priority(self):
        high, low = (item(value, author_matches=True) for value in ("30", "10"))
        _, duplicates, reason, candidate = self.collect(
            CollectionDriver([[high, low, low]], end=True), max_items=2)
        self.assertEqual((duplicates, reason, candidate), (1, "baseline", "30"))

    def test_stop_limits_and_priority(self):
        eligible = item("10", author_matches=True)
        high = item("30", author_matches=True)
        cases = [
            ("max_items", [high, eligible], True, 1),
            ("baseline", [high, eligible], True, 2),
            ("end", [high], True, 1),
            ("end", [], True, 1),
            ("max_items", [high, item("9", pinned=True, author_matches=True)], False, 1),
            ("max_scrolls", [item("9", author_matches=False)], False, 2),
            ("stall", [], False, 2),
        ]
        for expected, batch, end, max_items in cases:
            with self.subTest(expected=expected, batch=batch):
                items, _, reason, _ = self.collect(
                    CollectionDriver([batch], end=end),
                    max_scrolls=0, max_items=max_items, stall=1,
                )
                self.assertEqual(reason, expected)
                self.assertEqual(len(items), min(len(batch), max_items))

    def test_only_baseline_stop_advances_saved_checkpoint(self):
        site = {"match": "example.test", "service": "example", "author_selector": ".author",
                "item_selector": ".item", "text_selector": ".body"}
        profile = {"name": "main"}
        key = "main:example"
        for reason in ("baseline", "end", "stall", "max_scrolls", "max_items"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                baseline = root / "baseline.json"
                baseline.write_text(json.dumps({key: "10"}))
                page = Mock(url="https://example.test")
                newest = item("30", author_matches=True)
                batches = [[newest]]
                options = {"max_scrolls": 0}
                if reason == "baseline":
                    batches[0].append(item("10", author_matches=True))
                elif reason == "max_items":
                    options["max_items"] = 1
                    batches[0].append(item("10", author_matches=True))
                elif reason == "stall":
                    batches.append([newest])
                    options.update(stall=1, max_scrolls=1)
                driver = CollectionDriver(batches, end=reason == "end")
                with (patch.object(tabctl, "all_pages", return_value=[page]),
                      patch.object(tabctl, "load_profiles", return_value=[site]),
                      patch.object(tabctl, "SlideDriver", return_value=driver),
                      patch.object(tabctl, "BASELINE_FILE", baseline),
                      patch.object(tabctl, "OUT_DIR", root), redirect_stdout(io.StringIO())):
                    self.assertEqual(tabctl.cmd_extract(
                        Mock(), "", profile, all_items=True, **options), 0)
                exported = next(root.glob("*.md")).read_text()
                self.assertIn(f"stop_reason: {reason}", exported)
                expected = "30" if reason == "baseline" else "10"
                self.assertEqual(json.loads(baseline.read_text())[key], expected)

    def test_unconfigured_site_uses_body_and_reports_fallback(self):
        self.assert_body_fallback([], tabctl.SLIDE_FALLBACK)

    def test_site_without_item_selector_reports_body_fallback(self):
        self.assert_body_fallback([{"match": "example.test"}], "抽出セレクタ未設定")

    def test_site_with_only_item_selector_reports_body_fallback(self):
        self.assert_body_fallback(
            [{"match": "example.test", "item_selector": ".item"}], "抽出セレクタ未設定",
        )

    def assert_body_fallback(self, profiles, message):
        page = Mock(url="https://example.test")
        page.evaluate.side_effect = [[item("page text")], [0, 10, 10]]
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(tabctl, "all_pages", return_value=[page]),
              patch.object(tabctl, "load_profiles", return_value=profiles),
              patch.object(tabctl, "OUT_DIR", Path(directory)),
              patch.object(tabctl, "BASELINE_FILE", Path(directory) / "baseline.json"),
              redirect_stdout(io.StringIO()) as stdout):
            self.assertEqual(tabctl.cmd_extract(Mock(), "", all_items=True, max_scrolls=0), 0)
            exported = next(Path(directory).glob("*.md")).read_text()
            self.assertIn(message, exported)
            self.assertIn("page text", exported)
            self.assertIn(message, stdout.getvalue())
        self.assertEqual(page.evaluate.call_args_list[0].args, (tabctl.FALLBACK_JS,))

    def test_cli_rejects_both_extraction_modes(self):
        with (patch.object(sys, "argv", ["tabctl", "extract", "--scroll", "--all"]),
              redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit_context):
            tabctl.main()
        self.assertEqual(exit_context.exception.code, 2)

    def test_driver_uses_configured_target_ratio_and_marker(self):
        page = Mock()
        page.evaluate.side_effect = [[20, 100, 40], [40, 100, 40]]
        page.locator.return_value.count.return_value = 1
        driver = SlideDriver(page, {"slide": {
            "scroll_target": ".feed", "scroll_ratio": 0.5, "end_selector": ".end",
        }})
        position = driver.position()
        driver.scroll_batch(position)
        self.assertEqual(page.evaluate.call_args.args[1], {"selector": ".feed", "top": 40})
        page.mouse.wheel.assert_not_called()
        wait = page.wait_for_timeout.call_args.args[0]
        self.assertTrue(1200 <= wait <= 2800)
        self.assertTrue(driver.has_end_marker())
        page.locator.assert_called_once_with(".end")

    def test_driver_uses_one_wheel_at_target_center_when_scroll_does_not_move(self):
        page = Mock()
        page.evaluate.side_effect = [[60, 100, 40], [10, 20, 110, 60]]
        driver = SlideDriver(page, {"slide": {"scroll_target": ".feed"}})
        driver.scroll_batch(ScrollPosition(60, 100, 40))
        page.mouse.move.assert_called_once_with(60, 40)
        page.mouse.wheel.assert_called_once_with(0, 32)

    def test_window_scroll_uses_wheel_when_scroll_to_does_not_move(self):
        page = Mock()
        page.evaluate.side_effect = [[12, 100, 40], [120, 40]]
        SlideDriver(page, {}).scroll_batch(ScrollPosition(12, 100, 40))
        self.assertEqual(page.evaluate.call_args_list[0].args,
                         (_SCROLL_JS, {"selector": None, "top": 44}))
        page.mouse.move.assert_called_once_with(60, 20)
        page.mouse.wheel.assert_called_once_with(0, 32)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required to run scrolling JavaScript")
    def test_capture_rectangle_requires_scroll_target(self):
        result = subprocess.run(
            ["node", "-"],
            input=f"const document = {{querySelector: () => null}};\n({_RECT_JS})('.missing');",
            text=True, capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Error: Scroll target not found: .missing", result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required to run scrolling JavaScript")
    def test_window_scroll_uses_fallback_root_and_effective_viewport(self):
        harness = """
            const root = {scrollTop: 0, scrollHeight: 200, clientHeight: 85};
            const document = {scrollingElement: null, documentElement: root};
            const window = {
                innerHeight: 100,
                scrollTo: ({top}) => { root.scrollTop = top; }
            };
        """
        output = subprocess.check_output(
            ["node", "-"], input=harness + f"console.log(JSON.stringify(({_SCROLL_JS})"
            "({selector: null, top: 30})));", text=True,
        )
        self.assertEqual(json.loads(output), [30, 200, 85])

    @unittest.skipUnless(shutil.which("node"), "Node.js is required to run extraction JavaScript")
    def test_empty_site_batch_skips_body_fallback_only_in_all_mode(self):
        profile = {"item_selector": ".item", "text_selector": ".text"}
        harness = "const document = {body: {innerText: 'loading'}, querySelectorAll: () => []};\n"
        for all_items in (True, False):
            script = tabctl.extraction_script(profile, all_items=all_items)
            output = subprocess.check_output(
                ["node", "-"], input=harness + f"console.log(JSON.stringify(({script})()));",
                text=True,
            )
            expected = [] if all_items else [{"index": 1, "time": "", "text": "loading"}]
            self.assertEqual(json.loads(output), expected)

    def test_item_key_prefers_numeric_id_then_url_then_content(self):
        self.assertEqual(item_key(item("007", url="first")), item_key(item("7", url="second")))
        self.assertEqual(item_key(item("", url="same")), item_key(item("other", url="same")))
        self.assertNotEqual(item_key(item("", url="first")), item_key(item("", url="second")))
        self.assertNotEqual(item_key(item("", author="a")), item_key(item("", author="b")))
        self.assertNotEqual(item_key(item("", time="1")), item_key(item("", time="2")))


class SettingsTest(unittest.TestCase):
    def test_invalid_slide_settings(self):
        for settings in (
            None, [], {"scroll_ration": 0.5}, {"scroll_target": " "},
            {"end_selector": 1}, {"sticky_top": -1}, {"sticky_top": True},
            *({"scroll_ratio": value} for value in (0, -1, 1.01, True, "0.8", float("nan"), float("inf"))),
        ):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                slide_settings({"slide": settings})
        self.assertEqual(slide_settings({"slide": {"scroll_ratio": 1}}), {"scroll_ratio": 1})

    def test_cli_validates_slide_settings_before_connecting(self):
        config = Mock()
        config.read_text.return_value = json.dumps({
            "profiles": [{"match": "example.test", "slide": {"scroll_ration": 0.5}}],
        })
        with (patch.object(sys, "argv", ["tabctl", "extract", "--all"]),
              patch.object(tabctl, "load_browser_profiles", return_value=[{"name": "main"}]),
              patch.object(tabctl, "LOCAL_CONFIG", config),
              redirect_stderr(io.StringIO()) as stderr):
            self.assertEqual(tabctl.main(), 1)
        self.assertIn("scroll_ration", stderr.getvalue())


class ShotTest(unittest.TestCase):
    def test_cli_requires_full_for_shot_limits(self):
        for flag in ("--max-height", "--max-shots", "--sticky-top"):
            with (self.subTest(flag=flag), patch.object(sys, "argv", ["tabctl", "shot", flag, "1"]),
                  redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as error):
                tabctl.main()
            self.assertEqual(error.exception.code, 2)
            self.assertIn("--full", stderr.getvalue())

    def test_full_shot_reports_window_fallback(self):
        page = Mock(url="https://example.test")
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(tabctl, "all_pages", return_value=[page]),
              patch.object(tabctl, "load_profiles", return_value=[]),
              patch.object(tabctl, "OUT_DIR", Path(directory)),
              patch.object(tabctl, "capture_full", return_value=ShotResult(10, 1, False, "end")) as capture,
              redirect_stdout(io.StringIO()) as stdout):
            self.assertEqual(tabctl.cmd_shot(Mock(), "shot.png", "", full=True), 0)
        self.assertIn(tabctl.SLIDE_FALLBACK, stdout.getvalue())
        self.assertIsNone(capture.call_args.args[0].target)

    def driver(self, height=16):
        from PIL import Image

        driver = Mock()
        top = 3

        def position(value=None):
            nonlocal top
            if value is not None:
                # Clamp to the actual end. The final move differs from the requested step.
                top = min(value, max(0, height - 8))
            return ScrollPosition(top, height, 8)

        def capture():
            image = Image.new("RGB", (2, 8), "magenta")
            for y in range(2, 8):
                for x in range(2):
                    image.putpixel((x, y), (top + y, 0, 0))
            return image

        driver.position.side_effect = position
        driver.settle.side_effect = position
        driver.capture.side_effect = capture
        return driver

    def test_measured_positions_and_sticky_crop(self):
        from PIL import Image

        driver = self.driver(15)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "shot.png"
            result = capture_full(driver, path, max_height=30, max_shots=5, sticky_top=2)
            with Image.open(path) as image:
                self.assertEqual(image.size, (2, 15))
                self.assertEqual(image.getpixel((0, 1)), (255, 0, 255))
                self.assertEqual([image.getpixel((0, y)) for y in range(2, 15)],
                                 [(y, 0, 0) for y in range(2, 15)])
        self.assertEqual((result.shots, result.reason, result.truncated), (5, "end", False))
        driver.position.assert_called_with(3)

    def test_clips_to_document_and_distinguishes_exact_limit_from_truncation(self):
        for document, max_height, max_shots, expected in (
            (5, 8, 1, (5, 1, False, "end")),
            (16, 16, 5, (16, 5, False, "end")),
            (16, 12, 5, (12, 3, True, "max_height")),
            (16, 30, 1, (8, 1, True, "max_shots")),
        ):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                result = capture_full(
                    self.driver(document), Path(directory) / "shot.png",
                    max_height=max_height, max_shots=max_shots, sticky_top=2,
                )
                self.assertEqual((result.height, result.shots, result.truncated, result.reason),
                                 expected)

    def test_restores_position_even_when_capture_fails(self):
        driver = Mock()
        driver.position.return_value = ScrollPosition(3, 16, 8)
        driver.settle.return_value = ScrollPosition(0, 16, 8)
        driver.capture.side_effect = RuntimeError("capture failed")
        with self.assertRaisesRegex(RuntimeError, "capture failed"):
            capture_full(driver, "unused.png", max_height=30, max_shots=4, sticky_top=2)
        driver.position.assert_called_with(3)

    def test_restore_failure_preserves_capture_error(self):
        driver = Mock()
        driver.position.side_effect = [ScrollPosition(3, 16, 8), RuntimeError("restore failed")]
        driver.settle.return_value = ScrollPosition(0, 16, 8)
        driver.capture.side_effect = RuntimeError("capture failed")
        with self.assertRaisesRegex(RuntimeError, "capture failed"):
            capture_full(driver, "unused.png", max_height=30, max_shots=4, sticky_top=2)

    def test_invalid_limits_are_rejected_before_capture(self):
        for overrides in ({"max_height": 0}, {"max_shots": 0}, {"sticky_top": -1}, {"sticky_top": 8}):
            driver = Mock()
            driver.position.return_value = driver.settle.return_value = ScrollPosition(0, 16, 8)
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                capture_full(driver, "unused.png", **{
                    "max_height": 30, "max_shots": 4, "sticky_top": 2, **overrides,
                })
            driver.capture.assert_not_called()

    def test_height_limit_wins_when_document_grows_after_bottom_capture(self):
        from PIL import Image

        driver = Mock()
        bottom = ScrollPosition(0, 8, 8)
        driver.position.return_value = bottom
        driver.settle.side_effect = [bottom, ScrollPosition(2, 10, 8)]
        driver.capture.return_value = Image.new("RGB", (2, 8))
        with tempfile.TemporaryDirectory() as directory:
            result = capture_full(driver, Path(directory) / "shot.png",
                                  max_height=8, max_shots=1, sticky_top=0)
        self.assertEqual(result, ShotResult(8, 1, True, "max_height"))
        driver.capture.assert_called_once()

    def test_fractional_bottom_within_one_pixel_reaches_end(self):
        from PIL import Image

        driver = Mock()
        bottom = ScrollPosition(7.5, 16, 8)
        driver.position.return_value = driver.settle.return_value = bottom
        driver.capture.return_value = Image.new("RGB", (2, 8))
        with tempfile.TemporaryDirectory() as directory:
            result = capture_full(driver, Path(directory) / "shot.png",
                                  max_height=16, max_shots=1, sticky_top=0)
        self.assertEqual((result.truncated, result.reason), (False, "end"))

    def test_fractional_round_up_at_height_limit_allows_final_capture(self):
        from PIL import Image

        driver = Mock()
        near_bottom = ScrollPosition(7.6, 16, 8)
        bottom = ScrollPosition(8, 16, 8)
        driver.position.side_effect = [near_bottom, near_bottom, bottom, near_bottom]
        driver.settle.side_effect = [near_bottom, bottom, bottom]
        driver.capture.return_value = Image.new("RGB", (2, 8))
        with tempfile.TemporaryDirectory() as directory:
            result = capture_full(driver, Path(directory) / "shot.png",
                                  max_height=16, max_shots=3, sticky_top=0)
        self.assertEqual(result, ShotResult(16, 2, False, "end"))

    def test_short_frame_and_fractional_rounding_leave_no_black_rows(self):
        from PIL import Image

        driver = Mock()
        start, middle, bottom = (ScrollPosition(top, 16, 8) for top in (0, 4.6, 8))
        driver.position.side_effect = [start, start, middle, bottom, start]
        driver.settle.side_effect = [start, middle, bottom, bottom]
        color = (255, 0, 0)
        driver.capture.side_effect = [Image.new("RGB", (2, height), color)
                                      for height in (7, 8, 8)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "shot.png"
            result = capture_full(driver, path, max_height=16, max_shots=4, sticky_top=1)
            with Image.open(path) as image:
                self.assertEqual(image.getcolors(), [(32, color)])
        self.assertEqual(result, ShotResult(16, 3, False, "end"))
        self.assertEqual(driver.settle.call_args_list[1].args, (3,))
