"""Dry-run listing sessions.

Responsibilities: enforce origin and account checks, fill ledger values and
verify the resulting form through a restricted set of plugin primitives.
Public surface: ListingSession, posting_page.
Dependencies: plugin_rpc, post_state, posting_session.
"""
import re
import sys

from market_search import CHALLENGE_JS
from plugin_rpc import origin
from post_state import media_hashes, normalize_body

# ============================================================
# § 例外
# ============================================================
from plugin_rpc import SessionExpired
from post_state import SubmissionRefused

# ============================================================
# § セッション切れ判定
# ============================================================
from posting_session import session_check_js


# ============================================================
# § リスティングセッション
# ============================================================
class ListingSession:
    # ============================================================
    # § 状態と検証
    # ============================================================
    def __init__(self, state, page, site, entry, paths, exports, account_wait, settings=None):
        self.state = state
        self.page = page
        self.site = site
        self.config = site["listing"]
        self.entry = entry
        self.paths = paths
        self.exports = exports
        self.account_wait = account_wait
        self.settings = settings
        self.expected_origin = origin(self.config["sell_url"])
        self.filled = set()
        self.verified = False
        self.refused = False
        self.session_expired = False

    def check_origin(self):
        if origin(self.page.url) != self.expected_origin:
            raise ValueError("Listing page left its configured origin")

    def check_session(self):
        js = session_check_js(self.site, self.settings)
        if js is None:
            return
        try:
            expired = self.session_expired or self.page.evaluate(js)
        except Exception:
            return
        if expired:
            self.session_expired = True
            raise SessionExpired("Session expired")

    def verify_account(self):
        self.check_session()
        self.check_origin()
        try:
            actual, reason = self.account_wait(
                lambda: self.page.evaluate(self.site["account_check"]["js"]))
            if actual != self.entry["account_id"]:
                raise ValueError(reason)
        except Exception as exc:
            self.check_session()
            raise SubmissionRefused(f"Account verification failed: {exc}") from exc
        self.check_origin()

    def open_sell(self):
        url = self.config["sell_url"]
        if origin(url) != self.expected_origin:
            raise ValueError("Navigation outside configured listing origin")
        self.verified = False
        self.filled.clear()
        self.page.goto(url, wait_until="domcontentloaded", timeout=15000)
        self.check_session()
        if self.page.evaluate(CHALLENGE_JS) is True:
            raise ValueError("challenge_or_error_page")
        self.check_origin()
        self.verify_account()

    # ============================================================
    # § フォーム入力
    # ============================================================
    def _locator(self, field):
        selector = self.config["selectors"].get(field)
        if not selector:
            raise ValueError(f"Listing configuration is missing the {field} selector")
        target = self.page.locator(selector)
        if target.count() != 1:
            raise ValueError(f"Expected exactly one {field} field")
        return target

    def _values(self):
        return {"title": self.entry["listing_title"], "description": self.entry["body"],
                "price": str(self.entry["listing_price"])}

    def fill_field(self, field):
        values = self._values()
        if field not in values:
            raise ValueError("Unknown listing field")
        target = self._locator(field)
        current = target.input_value()
        if current != values[field]:
            if current:
                raise ValueError(f"Refusing to overwrite {field}")
            self.verified = False
            target.fill(values[field])
        self.filled.add(field)

    # ============================================================
    # § 読み戻し照合
    # ============================================================
    def verify_form(self):
        self.verified = False
        fields = {}
        for field, expected in self._values().items():
            actual = self._locator(field).input_value()
            if field == "price":
                expected = int(expected)
                match = re.fullmatch(
                    r"\s*[¥￥]?\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\s*円?\s*", actual)
                actual = int(match[1].replace(",", "")) if match else None
            elif field == "description":
                expected = expected.replace("\r\n", "\n").replace("\r", "\n").strip()
                actual = actual.replace("\r\n", "\n").replace("\r", "\n").strip()
            else:
                expected, actual = normalize_body(expected), normalize_body(actual)
            fields[field] = {"expected": expected, "actual": actual, "ok": expected == actual}
        if self.paths:
            expected = len(self.paths)
            actual = self._locator("media").evaluate("el => el.files.length")
            fields["media"] = {"expected": expected, "actual": actual, "ok": expected == actual}
        self.verified = all(item["ok"] for item in fields.values())
        return {"ok": self.verified, "fields": fields}

    # ============================================================
    # § プリミティブの振り分け
    # ============================================================
    def dispatch(self, method, **params):
        if method == "log":
            print(params["message"], file=sys.stderr)
            return None
        if method == "signal":
            reason = params.get("reason")
            if reason not in ("warning", "locked"):
                self.state.halt(True, "Plugin reported an unknown signal")
                raise ValueError("Unknown plugin signal")
            return self.state.halt(True, f"Plugin reported {reason}")
        if method == "navigate":
            if params.get("target") != "sell":
                raise ValueError("Unknown listing target")
            return self.open_sell()
        if method not in ("fill_field", "attach_file", "verify_form", "screenshot"):
            raise ValueError("Unknown primitive")
        self.check_session()
        self.check_origin()
        if method == "fill_field":
            return self.fill_field(params.get("field"))
        if method == "attach_file":
            self.verified = False
            if media_hashes(self.paths) != self.entry["media_hashes"]:
                self.refused = True
                raise ValueError("Attachment contents differ from the draft")
            self._locator("media").set_input_files([str(p) for p in self.paths])
            return None
        if method == "verify_form":
            return self.verify_form()
        self.exports.mkdir(parents=True, exist_ok=True)
        path = self.exports / f"listing-{self.entry['id']}.png"
        self.page.screenshot(path=str(path), timeout=5000)
        return str(path)


# ============================================================
# § ページの用意
# ============================================================
from posting_session import posting_page

__all__ = ["ListingSession", "posting_page"]
