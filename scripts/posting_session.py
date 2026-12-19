"""Posting sessions: one browser session per ledger entry.

Responsibilities: holding the safety invariants while a plugin drives
the browser (fixed origin, account verification, the core-side submit
gate), dispatching the plugin's RPC primitives, and confirming a
submission by extracting the live page (profile for posts, the target
conversation for replies).
Public surface: PostingSession, ReplySession, QuoteSession, posting_page,
ProfileExtractionError, SessionExpired (re-exported from plugin_rpc).
Dependencies: plugin_rpc, plugin_settings, post_state, scroll_extract.
"""
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlsplit

from plugin_rpc import SessionExpired, origin
from plugin_settings import SettingsRefused
from post_state import (
    RECONCILE_PAST_MINUTES, SubmissionRefused, match_post, media_hashes, normalize_body,
)
from scroll_extract import collect_scroll

__all__ = [
    "PostingSession", "IgPostSession", "ReplySession", "QuoteSession", "posting_page",
    "ProfileExtractionError",
    "TargetUnavailable", "SessionExpired",
]


# ============================================================
# § 例外
# ============================================================
class ProfileExtractionError(ValueError):
    """The profile produced no structured posts."""


class TargetUnavailable(ValueError):
    """The reply target is gone, or no longer matches the draft.

    Raised only for target-specific problems, so reconciliation can park
    that one entry and continue; infrastructure or account failures use
    their own exception types and keep the entry unknown.
    """


# ============================================================
# § セッション切れ判定（設定ファイルが名前で参照する判定の解決）
# ============================================================
def session_check_js(site, settings):
    name = (settings or {}).get("session", {}).get("expired_check")
    if not name:
        return None
    checks = site.get("session_checks")
    if not isinstance(checks, dict) or not isinstance(checks.get(name), str) or not checks[name].strip():
        raise SettingsRefused("Missing site session check")
    return checks[name]


# ============================================================
# § 投稿セッション
# ============================================================
class PostingSession:
    CLICK_TARGETS = {"composer", "close", "discard"}

    # ============================================================
    # § セッションの状態と検証
    # ============================================================
    def __init__(self, state, page, site, entry, paths, dry_run, extractor, account_wait, exports,
                 settings=None, config=None):
        self.settings = settings
        self.session_expired = False
        self.state = state
        self.page = page
        self.site = site
        self.config = config if config is not None else site["post"]
        self.entry = entry
        self.paths = paths
        self.dry_run = dry_run
        self.extractor = extractor
        self.account_wait = account_wait
        self.exports = exports
        self.expected_origin = origin(self.config["home_url"])
        self.max_scrolls = state.config.get("reconcile_max_scrolls", 3)
        if type(self.max_scrolls) is not int or self.max_scrolls < 0:
            raise ValueError("reconcile_max_scrolls must be a nonnegative integer")
        self.reconcile_minutes = state.config["reconcile_minutes"]
        if type(self.reconcile_minutes) is not int or self.reconcile_minutes < 0:
            raise ValueError("reconcile_minutes must be a nonnegative integer")
        self.reached = False
        self.attempted = False
        self.cleaned = False
        self.match = None
        self.refused = False
        self.extraction_failed = False

    def check_origin(self):
        if origin(self.page.url) != self.expected_origin:
            raise ValueError("Posting page left its configured origin")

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

    def navigate(self, url):
        if origin(url) != self.expected_origin:
            raise ValueError("Navigation outside configured posting origin")
        self.page.goto(url, wait_until="domcontentloaded", timeout=15000)
        self.check_session()
        self.check_origin()

    def open_home(self):
        self.navigate(self.config["home_url"])
        self.verify_account()

    def locator(self, target):
        return self.page.locator(self.config["selectors"][target]).first

    # ============================================================
    # § 完了確認の抽出と照合
    # ============================================================
    def extract_profile(self, *, wait_for_match=False):
        self.match = None
        self.check_origin()
        link = self.locator("profile_link")
        href = link.get_attribute("href")
        if not href:
            raise ValueError("Profile link has no URL")
        self.navigate(urljoin(self.page.url, href))
        self.verify_account()
        return self._collect_match(wait_for_match)

    def _excluded_ids(self):
        """Extra status IDs that must never count as this entry's confirmation."""
        return frozenset()

    def _candidate_items(self, batch):
        """Filter one extracted batch down to confirmation candidates."""
        return batch

    def _restart_collection(self):
        """Reset per-run matching state before a fresh pass from the top."""

    def _collect_match(self, wait_for_match=False, stop_on_older=True):
        self._restart_collection()
        deadline = time.monotonic()
        if wait_for_match:
            deadline += self.config.get("confirmation_wait_seconds", 10)
        oldest = (datetime.fromisoformat(self.entry["submitted_at"])
                  - timedelta(minutes=RECONCILE_PAST_MINUTES))
        account = self.entry["account_id"].removeprefix("@").casefold()

        excluded = self.state.confirmed_status_ids(self.entry["id"]) | self._excluded_ids()
        matched = None

        def reached_older_post(batch):
            nonlocal matched
            matched = match_post(self.entry, self._candidate_items(batch),
                                 self.reconcile_minutes, excluded)
            if matched:
                return True
            if not stop_on_older:
                return False
            for item in batch:
                if not item.get("id") or item.get("pinned"):
                    continue
                author = item.get("author")
                if (not isinstance(author, str) or author.removeprefix("@").casefold() != account
                        or item.get("author_matches") is False):
                    continue
                try:
                    stamp = datetime.fromisoformat(item.get("time", ""))
                except (TypeError, ValueError):
                    continue
                if stamp.tzinfo is not None and stamp < oldest:
                    return True
            return False

        def extract():
            self.check_origin()
            self.check_session()
            return self.page.evaluate(self.extractor)

        def wait_to_poll():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self.page.wait_for_timeout(min(1000, remaining * 1000))
            return True

        saw_structured = False
        while True:
            initial = extract()
            while not any(item.get("id") for item in initial) and wait_to_poll():
                initial = extract()
            first_batch = iter([initial])

            def extract_batch():
                batch = next(first_batch, None)
                return extract() if batch is None else batch

            items, _, _, _ = collect_scroll(
                self.page, extract_batch, self.max_scrolls, None, False, stop_when=reached_older_post,
            )
            saw_structured = saw_structured or any(item.get("id") for item in items)
            if matched or not wait_to_poll():
                break
            if self.max_scrolls:
                self.check_origin()
                self.page.evaluate("() => window.scrollTo(0, 0)")
                self._restart_collection()

        if not saw_structured:
            raise ProfileExtractionError("Profile extraction produced no structured posts")
        self.match = matched
        return self.match

    def body_text(self):
        return self.locator("body").evaluate(
            "(element) => element.value ?? element.innerText"
        )

    def _unexpected_media(self):
        selectors = self.config["selectors"]
        return (("media_ready" in selectors and self.locator("media_ready").is_visible())
                or ("media" in selectors and self.page.locator(selectors["media"]).evaluate_all(
                    "(inputs) => inputs.some(input => input.files?.length > 0)"
                )))

    def verify_composition(self):
        self.verify_account()
        if normalize_body(self.body_text()) != normalize_body(self.entry["body"]):
            raise ValueError("Composer text differs from the draft")

    # ============================================================
    # § 送信
    # ============================================================
    def submit(self):
        if self.reached:
            raise ValueError("Submit already requested")
        if self.dry_run:
            self.verify_composition()
            self.state.start(self.entry["profile"], self.entry["id"], dry_run=True)
            if not self.locator("submit").is_enabled():
                raise ValueError("Submit control is disabled")
            self.reached = True
            return {"dry_run": True}
        with self.state.submit_gate(self.entry["id"], self.verify_composition):
            self.attempted = True
            self.locator("submit").click()
        self.reached = True
        return {"dry_run": False}

    def screenshot(self):
        self.exports.mkdir(parents=True, exist_ok=True)
        path = self.exports / f"post-{self.entry['id']}.png"
        self.page.screenshot(path=str(path), timeout=5000)
        return str(path)

    # ============================================================
    # § プリミティブの振り分け（プラグインからの RPC）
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
        self.check_origin()
        if method == "submit":
            try:
                return self.submit()
            except SubmissionRefused:
                self.refused = True
                raise
        if method == "extract_profile":
            if not self.reached or self.dry_run:
                raise ValueError("Confirmation requires a real submit")
            if not normalize_body(self.entry["body"]):
                return None
            try:
                return self.extract_profile(wait_for_match=True)
            except ProfileExtractionError:
                self.extraction_failed = True
                raise
        if method == "query":
            target = self.locator(params["target"])
            present = target.is_visible()
            return {"present": present, "text": target.inner_text() if present else None}
        if method == "wait_for":
            self.locator(params["target"]).wait_for(state=params.get("state", "visible"))
            return None
        if method == "screenshot":
            return self.screenshot()
        if method == "navigate":
            if params["target"] != "home" or self.reached:
                raise ValueError("Unknown or unavailable navigation target")
            try:
                return self.open_home()
            except SubmissionRefused:
                self.refused = True
                raise
        if method == "click":
            target = params["target"]
            if (target not in self.CLICK_TARGETS or
                    self.config["selectors"][target] == self.config["selectors"]["submit"]):
                raise ValueError("Click target is outside the plugin contract")
            element = self.locator(target).element_handle()
            for submit in self.page.locator(self.config["selectors"]["submit"]).element_handles():
                if element.evaluate(
                    "(target, submit) => target.contains(submit) || submit.contains(target)",
                    submit,
                ):
                    raise ValueError("Click target overlaps the submit control")
            element.click()
        elif method == "fill":
            if self.reached:
                raise ValueError("Cannot fill after submit")
            if normalize_body(self.body_text()) or self._unexpected_media():
                raise ValueError("Composer already contains text or attachments")
            self.locator("body").fill(self.entry["body"])
        elif method == "attach_file":
            if self.reached:
                raise ValueError("Cannot attach files after submit")
            try:
                if media_hashes(self.paths) != self.entry["media_hashes"]:
                    raise ValueError("Attachment contents differ from the draft")
            except (OSError, ValueError):
                self.refused = True
                raise
            self.locator("media").set_input_files([str(path) for path in self.paths])
        elif method == "finish_cleanup":
            if not self.dry_run or not self.reached:
                raise ValueError("Cleanup acknowledgement requires dry-run submit")
            self.locator("body").wait_for(state="hidden")
            self.cleaned = True
        else:
            raise ValueError(f"Unknown primitive: {method}")
        return None


# ============================================================
# § Instagram 写真投稿（プロフィール一覧と個別投稿での照合）
# ============================================================
IG_GRID_JS = """() => {
    const posts = new Map();
    for (const link of document.querySelectorAll('a[href*="/p/"]')) {
        const url = new URL(link.href);
        if (url.origin !== location.origin) continue;
        const code = url.pathname.match(/[/]p[/]([^/]+)[/]?$/)?.[1];
        if (code && !posts.has(code)) posts.set(code, {code, url: url.href});
    }
    return [...posts.values()];
}"""

IG_POST_JS = """() => {
    const main = document.querySelector('main');
    return {time: main?.querySelector('time[datetime]')?.dateTime ?? null,
            text: main?.innerText ?? ''};
}"""


class IgPostSession(PostingSession):
    """Captionless confirmation requires a pre-send grid snapshot."""

    CLICK_TARGETS = PostingSession.CLICK_TARGETS | {"next"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._pre_codes = None
        self._attached = False
        scheme, host, port = self.expected_origin
        if ":" in host:
            host = f"[{host}]"
        if port is not None:
            host = f"{host}:{port}"
        self.profile_url = f"{scheme}://{host}/{self.entry['account_id']}/"

    def open_home(self):
        super().open_home()
        if not self.dry_run:
            self.navigate(self.profile_url)
            self.verify_account()

            def grid_codes():
                return {item["code"] for item in self.page.evaluate(IG_GRID_JS)
                        if item.get("code")}

            codes = grid_codes()
            for _ in range(10):
                if codes:
                    break
                self.page.wait_for_timeout(500)
                codes = grid_codes()
            self._pre_codes = codes | grid_codes()
            self.navigate(self.config["home_url"])

    def _unexpected_media(self):
        # The editor exposes the caption only after the verified upload.
        return not self._attached and super()._unexpected_media()

    def _verify_post(self, item):
        url = item["url"]
        self.navigate(url)
        parts = urlsplit(self.page.url).path.removesuffix("/").split("/")
        if (len(parts) != 4 or parts[1].casefold() != self.entry["account_id"].casefold()
                or parts[2] != "p" or parts[3] != item["code"]):
            return None
        body = normalize_body(self.entry["body"])
        if not body and self._pre_codes is None:
            return None
        post = self.page.evaluate(IG_POST_JS)
        submitted = datetime.fromisoformat(self.entry["submitted_at"])
        try:
            stamp = datetime.fromisoformat(post.get("time"))
            if not (submitted - timedelta(minutes=RECONCILE_PAST_MINUTES) <= stamp
                    <= submitted + timedelta(minutes=self.reconcile_minutes)):
                return None
        except (TypeError, ValueError):
            return None
        if body and body not in normalize_body(post.get("text", "")):
            return None
        return {"status_id": item["code"], "status_url": url}

    def extract_profile(self, *, wait_for_match=False):
        self.match = None
        self.check_origin()
        self.navigate(self.profile_url)
        self.verify_account()
        # Without a caption or snapshot, reconciliation needs human review even on an empty grid.
        if not normalize_body(self.entry["body"]) and self._pre_codes is None:
            return None
        deadline = time.monotonic()
        if wait_for_match:
            deadline += self.config.get("confirmation_wait_seconds", 10)
        excluded = self.state.confirmed_status_ids(self.entry["id"]) | (self._pre_codes or set())
        saw_codes = False
        while True:
            for item in self.page.evaluate(IG_GRID_JS):
                if not item.get("code"):
                    continue
                saw_codes = True
                if item["code"] not in excluded:
                    try:
                        if origin(item["url"]) != self.expected_origin:
                            continue
                    except ValueError:
                        continue
                    self.match = self._verify_post(item)
                    if self.match:
                        break
            remaining = deadline - time.monotonic()
            if self.match or remaining <= 0:
                break
            self.page.wait_for_timeout(min(1000, remaining * 1000))
            self.navigate(self.profile_url)
            self.verify_account()
        if not saw_codes:
            raise ProfileExtractionError("Profile extraction produced no structured posts")
        return self.match

    def dispatch(self, method, **params):
        if method == "extract_profile":
            self.check_origin()
            if not self.reached or self.dry_run:
                raise ValueError("Confirmation requires a real submit")
            try:
                return self.extract_profile(wait_for_match=True)
            except ProfileExtractionError:
                self.extraction_failed = True
                raise
        result = super().dispatch(method, **params)
        if method == "attach_file":
            self._attached = True
        elif method == "click" and params["target"] == "close":
            self._attached = False
        return result


# ============================================================
# § リプライ用セッション（対象ポストへの遷移・同一性確認・会話での照合）
# ============================================================
class ReplySession(PostingSession):
    """A posting session aimed at one target post instead of the home feed.

    The target (URL, ID, author) lives only in the ledger entry; the plugin
    never receives it. Navigation and confirmation both use the entry.
    """

    def _target_id(self):
        return self.entry["reply_to_id"]

    def _target_url(self):
        return self.entry["reply_to_url"]

    def _target_author(self):
        return self.entry["reply_to_author"]

    def open_target(self):
        self.navigate(self._target_url())
        self.verify_account()
        self.verify_target()

    def verify_target(self):
        """Confirm the target post exists on its page and is by the drafted author.

        Fail closed: the extractor must positively corroborate that the
        displayed author and the permalink author agree (author_matches).
        """
        self.check_origin()
        target_id = str(self._target_id())
        author = self._target_author().removeprefix("@").casefold()
        for _ in range(5):
            for item in self.page.evaluate(self.extractor):
                if str(item.get("id")) != target_id:
                    continue
                actual = item.get("author")
                if (not isinstance(actual, str)
                        or actual.removeprefix("@").casefold() != author
                        or item.get("author_matches") is not True):
                    raise TargetUnavailable("Reply target author differs from the draft")
                return
            self.page.wait_for_timeout(1000)
        raise TargetUnavailable("Reply target was not found on its page")

    def verify_composition(self):
        """Re-verify the target at submit time, not only when the page opened."""
        super().verify_composition()
        self.verify_target()

    def _excluded_ids(self):
        """The target post itself must never count as its own reply."""
        return frozenset({str(self._target_id())})

    def _candidate_items(self, batch):
        """Only items below the target on the page can be the new reply.

        Ancestors precede the target in extraction order; anything at or
        above it (including an identical earlier post by the same account)
        is dropped. The position is re-evaluated for every batch that
        contains the target, and _restart_collection clears the seen flag
        whenever a fresh pass starts from the top of the page, so a
        repeated batch can never re-admit an ancestor.
        """
        items = []
        for item in batch:
            if str(item.get("id")) == str(self._target_id()):
                self._target_seen = True
                continue
            if getattr(self, "_target_seen", False):
                items.append(item)
        return items

    def _restart_collection(self):
        self._target_seen = False

    def _target_article(self):
        # Bind the reply control to the article that carries the target's
        # own permalink. The link may end at the ID or continue with a
        # query, fragment or path suffix, so all four forms count as
        # "carries the permalink"; longer IDs that merely contain the
        # target's digits match none of them. Refuse ambiguity: if a
        # quote or reference elsewhere on the page also matches, the
        # count is not one and the run stops instead of guessing.
        target_id = self._target_id()
        link = self.page.locator(
            f"a[href$='/status/{target_id}'], a[href*='/status/{target_id}?'], "
            f"a[href*='/status/{target_id}/'], a[href*='/status/{target_id}#']")
        articles = self.page.locator(self.site["item_selector"], has=link)
        if articles.count() != 1:
            raise ValueError("Reply target article is not unique on this page")
        return articles

    def locator(self, target):
        if target == "composer":
            articles = self._target_article()
            return articles.locator(self.config["selectors"]["composer"]).first
        return super().locator(target)

    def extract_conversation(self, *, wait_for_match=False):
        self.match = None
        self._target_seen = False
        self.check_origin()
        self.navigate(self._target_url())
        self.verify_account()
        self.verify_target()
        # Conversation pages are not chronological (ancestors precede the
        # target, replies may be ranked), so the profile feed's
        # stop-at-an-older-post rule must not cut the search short.
        return self._collect_match(wait_for_match, stop_on_older=False)

    def dispatch(self, method, **params):
        if method == "navigate":
            raise ValueError("Reply sessions stay on the target page")
        if method == "extract_conversation":
            if not self.reached or self.dry_run:
                raise ValueError("Confirmation requires a real submit")
            if not normalize_body(self.entry["body"]):
                return None
            try:
                return self.extract_conversation(wait_for_match=True)
            except ProfileExtractionError:
                self.extraction_failed = True
                raise
        if method == "extract_profile":
            raise ValueError("Reply sessions confirm via extract_conversation")
        return super().dispatch(method, **params)


# ============================================================
# § 引用（対象記事から開始しプロフィールで照合）
# ============================================================
QUOTE_MEDIA_JS = (
    "(el) => el.querySelector('video') !== null "
    "|| [...el.querySelectorAll('img')].some(img => (img.src || '').startsWith('blob:'))"
)


class QuoteSession(ReplySession):
    CLICK_TARGETS = {"composer", "quote_menu", "close", "discard"}

    def __init__(self, *args, **kwargs):
        paths = args[4] if len(args) > 4 else kwargs.get("paths", [])
        if paths:
            raise ValueError("Quote with media is not supported yet")
        super().__init__(*args, **kwargs)

    def _unexpected_media(self):
        # The quote composer renders the quoted post inside the attachments
        # area, so mere visibility of media_ready is expected; only an actual
        # upload (blob preview / video) or a filled file input is unexpected.
        selectors = self.config["selectors"]
        if "media_ready" in selectors:
            ready = self.locator("media_ready")
            if ready.count() and ready.evaluate(QUOTE_MEDIA_JS):
                return True
        if "media" in selectors and self.page.locator(selectors["media"]).evaluate_all(
            "(inputs) => inputs.some(input => input.files?.length > 0)"
        ):
            return True
        return False

    def _target_id(self):
        return self.entry["quote_of_id"]

    def _target_url(self):
        return self.entry["quote_of_url"]

    def _target_author(self):
        return self.entry["quote_of_author"]

    def _candidate_items(self, batch):
        return batch

    def _restart_collection(self):
        pass

    def dispatch(self, method, **params):
        if method == "extract_profile":
            return PostingSession.dispatch(self, method, **params)
        if method == "extract_conversation":
            raise ValueError("Quote sessions confirm via extract_profile")
        return super().dispatch(method, **params)


# ============================================================
# § ページの用意（CDP 接続と新規ページ）
# ============================================================
@contextmanager
def posting_page(profile):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(
            f"http://127.0.0.1:{profile['cdp_port']}", timeout=10000)
        page = browser.contexts[0].new_page()
        page.set_default_timeout(5000)
        try:
            yield page
        finally:
            page.close()
