"""Browser sessions for Mastodon.

Responsibilities: clear persistent composers, bind actions to permalinks,
and verify profile navigation and follow state.
Public surface: MastodonPostSession, MastodonReplySession,
MastodonReactionSession, MastodonFollowSession.
Dependencies: action_session, post_state, posting_session.
"""
from urllib.parse import urlsplit

from action_session import FollowSession, ReactionSession
from post_state import normalize_body
from posting_session import PostingSession, ReplySession, TargetUnavailable

__all__ = ["MastodonPostSession", "MastodonReplySession",
           "MastodonReactionSession", "MastodonFollowSession"]


# ============================================================
# § 常設コンポーザの後片付けと対象記事の特定
# ============================================================
class _ComposerCleanup:
    def dispatch(self, method, **params):
        if method != "finish_cleanup":
            return super().dispatch(method, **params)
        self.check_origin()
        if not self.dry_run or not self.reached:
            raise ValueError("Cleanup acknowledgement requires dry-run submit")
        if self.paths:
            raise ValueError("Dry-run cleanup cannot remove attached media")
        self._cancel_pending()
        self._clear_composer()
        self.cleaned = True
        return None

    def _cancel_pending(self):
        pass

    def _clear_composer(self):
        selectors = self.config["selectors"]
        if selectors.get("body") == selectors.get("submit"):
            raise ValueError("Composer body selector must differ from submit")
        element = self.locator("body").element_handle()
        if element is None:
            raise ValueError("Composer body is not available")
        for submit in self.page.locator(selectors["submit"]).element_handles():
            if element.evaluate(
                "(target, submit) => target.contains(submit) || submit.contains(target)",
                submit,
            ):
                raise ValueError("Composer element overlaps the submit control")
        element.click()
        body = self.locator("body")
        body.press("Control+A")
        body.press("Backspace")
        if normalize_body(self.body_text()):
            raise ValueError("Composer text could not be cleared")


class _PermalinkTarget:
    def _target_article(self):
        path = urlsplit(self._target_url()).path.rstrip("/")
        if not path or "'" in path or "\\" in path:
            raise ValueError("Missing or unsupported target permalink path")
        link = self.page.locator(
            f"a[href$='{path}'], a[href*='{path}?'], "
            f"a[href*='{path}/'], a[href*='{path}#']")
        articles = self.page.locator(self.site["item_selector"], has=link)
        if articles.count() != 1:
            raise ValueError("Target article is not unique on this page")
        return articles


# ============================================================
# § 投稿・返信・お気に入り
# ============================================================
class MastodonPostSession(_ComposerCleanup, PostingSession):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        scheme, host, port = self.expected_origin
        if ":" in host:
            host = f"[{host}]"
        if port is not None:
            host = f"{host}:{port}"
        self.profile_url = f"{scheme}://{host}/@{self.entry['account_id']}"

    def extract_profile(self, *, wait_for_match=False):
        self.match = None
        self.check_origin()
        self.navigate(self.profile_url)
        self.verify_account()
        return self._collect_match(wait_for_match)


class MastodonReplySession(_ComposerCleanup, _PermalinkTarget, ReplySession):
    def _cancel_pending(self):
        if "close" in self.config["selectors"]:
            close = self.locator("close")
            if close.count() > 0 and close.is_visible():
                self.dispatch("click", target="close")


class MastodonReactionSession(_PermalinkTarget, ReactionSession):
    """Limit favourite state checks to the target status."""


# ============================================================
# § フォロー
# ============================================================
_FOLLOWING = {"フォロー中", "フォロー解除", "following", "unfollow"}
_NOT_FOLLOWING = {"フォロー", "フォローする", "follow"}


class MastodonFollowSession(FollowSession):
    def _state_button(self):
        selectors = self.config["selectors"]
        scope = self.page.locator(selectors["scope"]) if "scope" in selectors else self.page
        candidates = dict.fromkeys(selectors[key] for key in ("following", "not_following"))
        buttons = scope.locator(", ".join(candidates)).element_handles()
        if len(buttons) != 1:
            raise TargetUnavailable("Could not identify a unique follow button")
        button = buttons[0]
        label = " ".join(button.inner_text().split()).casefold()
        if label in _FOLLOWING:
            return "following", button
        if label in _NOT_FOLLOWING:
            return "not_following", button
        raise TargetUnavailable("Could not classify the follow button state")

    def verify_target(self):
        self.check_origin()
        account = self.entry["target_account"].casefold()
        handle = urlsplit(self.page.url).path.removeprefix("/").partition("/")[0]
        if handle.removeprefix("@").casefold() != account:
            raise TargetUnavailable("Profile differs from the draft")
        if account == self.entry["account_id"].removeprefix("@").casefold():
            raise TargetUnavailable("Cannot follow yourself")
        for attempt in range(11):
            try:
                self._state_button()
                return
            except TargetUnavailable:
                if attempt == 10:
                    raise
                self.page.wait_for_timeout(500)
