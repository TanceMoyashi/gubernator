"""Browser sessions for Bluesky.

Responsibilities: bind actions to focused posts and verify thread posts and follows.
Public surface: BlueskyPostSession, BlueskyReplySession,
BlueskyReactionSession, BlueskyFollowSession.
Dependencies: action_session, post_state, posting_session.
"""
import time
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from action_session import FollowSession, ReactionSession
from post_state import RECONCILE_PAST_MINUTES, normalize_body
from posting_session import PostingSession, ProfileExtractionError, ReplySession, TargetUnavailable

__all__ = ["BlueskyPostSession", "BlueskyReplySession",
           "BlueskyReactionSession", "BlueskyFollowSession"]


# ============================================================
# § 対象記事の特定
# ============================================================
_THREAD_SELECTOR = '[data-testid^="postThreadItem-by-"]'
_FOCUS = "const selector = '" + _THREAD_SELECTOR + "';" + r"""
    // The focused post has a full timestamp line instead of a self-link.
    function findFocus(items) {
        const matches = [];
        items.forEach((item, index) => {
            for (const line of item.innerText.split('\n').reverse()) {
                const dateText = line.trim().replace(/\s+/g, ' ');
                const first = /^(\d{1,2}:\d{2}\s+[AP]M)\s*·\s*([A-Za-z]{3,9} \d{1,2}, \d{4})$/.exec(dateText);
                const second = /^([A-Za-z]{3,9} \d{1,2}, \d{4}) at (\d{1,2}:\d{2}\s+[AP]M)$/.exec(dateText);
                if (!first && !second) continue;
                const date = new Date(first ? first[2] + ' ' + first[1] : second[1] + ' ' + second[2]);
                matches.push({index, dateText, date,
                              handle: item.dataset.testid.slice('postThreadItem-by-'.length)});
                break;
            }
        });
        return matches;
    }
"""

_THREAD_FOCUS = """() => {""" + _FOCUS + """
    return findFocus(document.querySelectorAll(selector))
        .map(({index, handle}) => ({index, handle}));
}"""


class _ThreadVerify:
    def _focus_index(self):
        self.check_origin()
        path = urlsplit(self._target_url()).path
        author = self._target_author().removeprefix("@").casefold()
        for attempt in range(5):
            if attempt:
                self.page.wait_for_timeout(1000)
            matches = self.page.evaluate(_THREAD_FOCUS)
            if (len(matches) == 1 and matches[0]["handle"].casefold() == author
                    and urlsplit(self.page.url).path == path):
                return matches[0]["index"]
        return None

    def verify_target(self):
        if self._focus_index() is None:
            raise TargetUnavailable("Could not identify a unique target post")

    def _target_article(self):
        index = self._focus_index()
        if index is None:
            raise ValueError("Target article is not unique on this page")
        return self.page.locator(_THREAD_SELECTOR).nth(index)


# ============================================================
# § 投稿候補とスレッド本投稿の照合
# ============================================================
_BODY_TEXT = r"""
    const bodyText = item => [...item.querySelectorAll('div[dir="auto"]')]
        .filter(el => {
            const excluded = el.closest('a, [data-testid*="quote" i]');
            return !excluded || excluded === item || !item.contains(excluded);
        })
        .map(el => el.innerText).join('\n');
"""

_CANDIDATES = r"""({account, thread}) => {""" + _BODY_TEXT + _FOCUS + r"""
    const items = [...document.querySelectorAll(thread ? selector :
        selector + ', [data-testid^="feedItem-by-"]')];
    let start = 0;
    if (thread) {
        const matches = findFocus(items);
        if (matches.length !== 1) return [];
        start = matches[0].index + 1;
    }
    const posts = new Map();
    for (const item of items.slice(start)) {
        const handle = item.dataset.testid.replace(/^(feedItem|postThreadItem)-by-/, '');
        if (handle.toLowerCase() !== account.toLowerCase()) continue;
        for (const link of item.querySelectorAll('a[href*="/post/"]')) {
            const match = /^\/profile\/([^/]+)\/post\/([a-z0-9]+)$/.exec(link.pathname);
            if (link.origin !== location.origin || !match ||
                match[1].toLowerCase() !== account.toLowerCase()) continue;
            const id = match[2];
            posts.set(id, {id, url: link.origin + link.pathname, text: bodyText(item)});
            break;
        }
    }
    return [...posts.values()];
}"""

_POST = """() => {""" + _BODY_TEXT + _FOCUS + """
    const items = document.querySelectorAll(selector);
    const matches = findFocus(items);
    if (matches.length !== 1) return null;
    const {index, handle, dateText, date} = matches[0];
    if (Number.isNaN(date.getTime())) return null;
    return {author: handle, text: bodyText(items[index]), dateText, time: date.toISOString()};
}"""


def _in_window(submitted_at, timestamp, minutes):
    try:
        submitted = datetime.fromisoformat(submitted_at)
        stamp = datetime.fromisoformat(timestamp)
        return (stamp.tzinfo is not None
                and submitted - timedelta(minutes=RECONCILE_PAST_MINUTES) <= stamp
                <= submitted + timedelta(minutes=minutes))
    except (ValueError, TypeError):
        return False


class _PostVerifier:
    def __init__(self, state, page, site, entry, paths, *args, **kwargs):
        if paths:
            raise ValueError("Media attachments are not supported for Bluesky yet")
        super().__init__(state, page, site, entry, paths, *args, **kwargs)

    def dispatch(self, method, **params):
        if method == "attach_file":
            raise ValueError("Media attachments are not supported for Bluesky yet")
        return super().dispatch(method, **params)

    def _verify_post(self, item):
        self.navigate(item["url"])
        if urlsplit(self.page.url).path.casefold() != urlsplit(item["url"]).path.casefold():
            return None
        # The client renders the thread after DOMContentLoaded.
        for attempt in range(5):
            if attempt:
                self.page.wait_for_timeout(500)
            post = self.page.evaluate(_POST)
            if post:
                break
        body = normalize_body(self.entry["body"])
        if (post and body and post["author"].casefold() == self.entry["account_id"].casefold()
                and body in normalize_body(post["text"])
                and _in_window(self.entry["submitted_at"], post.get("time"), self.reconcile_minutes)):
            return {"status_id": item["id"], "status_url": item["url"]}
        return None

    def _collect_posts(self, url, excluded_ids, wait_for_match, *, thread):
        self.match = None
        self.check_origin()
        excluded = (set(excluded_ids) | self.state.confirmed_status_ids(self.entry["id"])
                    | self._excluded_ids())
        body = normalize_body(self.entry["body"])
        account = self.entry["account_id"]
        params = {"account": account, "thread": thread}
        saw_posts = False
        deadline = time.monotonic()
        if wait_for_match:
            deadline += self.config.get("confirmation_wait_seconds", 10)
        while True:
            self.navigate(url)
            self.verify_account()
            if thread:
                self.verify_target()
            items = self.page.evaluate(_CANDIDATES, params)
            if not items and not thread:
                for _ in range(4):
                    self.page.wait_for_timeout(500)
                    items = self.page.evaluate(_CANDIDATES, params)
                    if items:
                        break
            for item in items:
                if not item.get("id") or not item.get("url"):
                    continue
                saw_posts = True
                if body and item["id"] not in excluded and body in normalize_body(item["text"]):
                    self.match = self._verify_post(item)
                    if self.match:
                        return self.match
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.page.wait_for_timeout(min(1000, remaining * 1000))
        if not thread and not saw_posts:
            raise ProfileExtractionError("Profile extraction produced no structured posts")
        return None


# ============================================================
# § 投稿・返信・いいね
# ============================================================
class BlueskyPostSession(_PostVerifier, PostingSession):
    def extract_profile(self, excluded_ids=(), *, wait_for_match=False):
        scheme, host, port = self.expected_origin
        if ":" in host:
            host = f"[{host}]"
        if port is not None:
            host = f"{host}:{port}"
        url = f"{scheme}://{host}/profile/{self.entry['account_id']}"
        return self._collect_posts(url, excluded_ids, wait_for_match, thread=False)

class BlueskyReplySession(_ThreadVerify, _PostVerifier, ReplySession):
    def extract_conversation(self, excluded_ids=(), *, wait_for_match=False):
        return self._collect_posts(self._target_url(), excluded_ids, wait_for_match, thread=True)


class BlueskyReactionSession(_ThreadVerify, ReactionSession):
    """Limit reaction state checks to the target post."""


# ============================================================
# § フォロー
# ============================================================
class BlueskyFollowSession(FollowSession):
    def _state_button(self):
        account = self.entry["target_account"].casefold()
        matches = []
        for name in ("following", "not_following"):
            for button in self.state_locator(name).element_handles():
                label = button.get_attribute("aria-label")
                if label is None:
                    continue
                label_cf = label.casefold()
                if label_cf == account or label_cf.endswith((" " + account, "@" + account)):
                    matches.append((name, button))
        if len(matches) > 1:
            raise TargetUnavailable("Could not identify a unique follow button")
        return matches[0] if matches else None

    def _read_once(self):
        match = self._state_button()
        return match[0] if match else None

    def _toggle(self, name):
        match = self._state_button()
        if not match or match[0] != name:
            raise TargetUnavailable("Follow state changed before toggle")
        return match[1]

    def verify_target(self):
        account = self.entry["target_account"].casefold()
        if account == self.entry["account_id"].removeprefix("@").casefold():
            raise TargetUnavailable("Cannot follow yourself")
        for attempt in range(11):
            if attempt:
                self.page.wait_for_timeout(500)
            self.check_origin()
            parts = urlsplit(self.page.url).path.removeprefix("/").removesuffix("/").split("/")
            if len(parts) != 2 or parts[0] != "profile" or parts[1].casefold() != account:
                raise TargetUnavailable("Profile differs from the draft")
            try:
                if self._state_button():
                    return
            except TargetUnavailable:
                if attempt == 10:
                    raise
        raise TargetUnavailable("Could not identify a follow button")
