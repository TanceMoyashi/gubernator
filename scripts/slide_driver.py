"""Interpret site slide settings and interact with the browser."""
import random
from dataclasses import dataclass
from io import BytesIO


@dataclass(frozen=True)
class ScrollPosition:
    top: float
    height: int
    viewport: int


_SCROLL_JS = """({selector, top}) => {
    const target = selector ? document.querySelector(selector)
        : document.scrollingElement || document.documentElement || document.body;
    if (!target) throw new Error('Scroll target not found: ' + selector);
    if (top !== null) (selector ? target : window).scrollTo({top, behavior: 'instant'});
    const viewport = selector ? target.clientHeight : Math.min(target.clientHeight, window.innerHeight);
    return [target.scrollTop, target.scrollHeight, viewport];
}"""

_RECT_JS = """selector => {
    const target = document.querySelector(selector);
    if (!target) throw new Error('Scroll target not found: ' + selector);
    const rect = target.getBoundingClientRect();
    const x = Math.round(rect.left + target.clientLeft);
    const y = Math.round(rect.top + target.clientTop);
    return [x, y, x + target.clientWidth, y + target.clientHeight];
}"""


def slide_settings(profile):
    settings = (profile or {}).get("slide", {})
    if not isinstance(settings, dict):
        raise ValueError("slide must be an object")
    unknown = settings.keys() - {"scroll_target", "scroll_ratio", "end_selector", "sticky_top"}
    if unknown:
        raise ValueError(f"Unknown slide settings: {', '.join(sorted(unknown))}")
    for key in ("scroll_target", "end_selector"):
        if key in settings and (not isinstance(settings[key], str) or not settings[key].strip()):
            raise ValueError(f"slide.{key} must be a non-empty CSS selector")
    ratio = settings.get("scroll_ratio", 0.8)
    if type(ratio) not in (int, float) or not 0 < ratio <= 1:
        raise ValueError("slide.scroll_ratio must be a number in (0, 1]")
    sticky = settings.get("sticky_top", 0)
    if type(sticky) is not int or sticky < 0:
        raise ValueError("slide.sticky_top must be a nonnegative integer")
    return settings


class SlideDriver:
    def __init__(self, page, profile, extract_script=None):
        self.page = page
        self.settings = slide_settings(profile)
        self.target = self.settings.get("scroll_target")
        self.sticky_top = self.settings.get("sticky_top", 0)
        self.extract_script = extract_script

    def collect(self):
        return self.page.evaluate(self.extract_script)

    def has_end_marker(self):
        selector = self.settings.get("end_selector")
        return bool(selector and self.page.locator(selector).count())

    def position(self, top=None):
        return ScrollPosition(*self.page.evaluate(_SCROLL_JS, {"selector": self.target, "top": top}))

    def scroll_batch(self, position):
        distance = position.viewport * self.settings.get("scroll_ratio", 0.8)
        step = max(1, round(min(distance, position.height)))
        moved = self.position(position.top + step)
        if moved.top == position.top:
            if self.target:
                x, y, right, bottom = self.page.evaluate(_RECT_JS, self.target)
            else:
                x, y = 0, 0
                right, bottom = self.page.evaluate("() => [window.innerWidth, window.innerHeight]")
            self.page.mouse.move((x + right) / 2, (y + bottom) / 2)
            self.page.mouse.wheel(0, step)
        self.page.wait_for_timeout(random.uniform(1200, 2800))

    def settle(self, top):
        position = self.position(top)
        # Allow scroll handlers and rendering to settle, with a bounded wait.
        stable_samples = 0
        for _ in range(10):
            self.page.wait_for_timeout(150)
            current = self.position()
            stable_samples = stable_samples + 1 if current == position else 0
            if stable_samples == 2:
                return current
            position = current
        return position

    def capture(self):
        from PIL import Image

        with Image.open(BytesIO(self.page.screenshot(scale="css"))) as screenshot:
            if not self.target:
                return screenshot.convert("RGB")
            x, y, right, bottom = self.page.evaluate(_RECT_JS, self.target)
            if x < 0 or y < 0 or right > screenshot.width or bottom > screenshot.height:
                raise ValueError("shot --full requires the scroll target to fit inside the viewport")
            return screenshot.crop((x, y, right, bottom)).convert("RGB")
