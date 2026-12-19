"""Browser sessions for desired-state actions.

Responsibilities: verify targets, read state and gate each toggle.
Public surface: ActionSession, ReactionSession, FollowSession, TargetUnavailable.
Dependencies: posting_session, post_state.
"""
from urllib.parse import urlsplit

from post_state import SubmissionRefused
from posting_session import PostingSession, ReplySession, TargetUnavailable

__all__ = ["ActionSession", "ReactionSession", "FollowSession", "TargetUnavailable"]


# ============================================================
# § 状態の判定と変更
# ============================================================
class ActionSession(PostingSession):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.states = [key for key in self.config["selectors"] if key not in {"confirm", "scope"}]
        if self.entry["desired"] not in self.states:
            raise ValueError("Missing selector for desired state")

    def state_locator(self, name):
        return self.page.locator(self.config["selectors"][name])

    def _read_once(self):
        counts = {name: self.state_locator(name).count() for name in self.states}
        if sum(counts.values()) == 1:
            return next(name for name, count in counts.items() if count == 1)
        return None

    def read_state(self):
        for attempt in range(11):
            if attempt:
                self.page.wait_for_timeout(500)
            try:
                state = self._read_once()
            except TargetUnavailable:
                if attempt == 10:
                    raise
                continue
            if state is not None:
                return state
        raise ValueError("Could not determine current state")

    def _target_url(self):
        return self.entry["target_url"]

    def verify_target(self):
        raise NotImplementedError

    def open_target(self):
        self.navigate(self._target_url())
        self.verify_for_action()
        self.initial_state = self.read_state()

    def verify_for_action(self):
        self.verify_account()
        self.verify_target()

    def _toggle(self, name):
        return self.state_locator(name).first

    def _click_toggle(self, name):
        self._toggle(name).click()

    def apply(self):
        if self.attempted:
            raise ValueError("Action already attempted")
        current = self.read_state()
        if current == self.entry["desired"]:
            raise ValueError("Already in the desired state")
        if self.dry_run:
            if not self._toggle(current).is_visible():
                raise ValueError("Toggle is not visible")
        else:
            with self.state.action_gate(self.entry["id"], self.verify_for_action):
                self.attempted = True
                self._click_toggle(current)
                if "confirm" in self.config["selectors"]:
                    confirm = self.locator("confirm")
                    for attempt in range(11):
                        if attempt:
                            self.page.wait_for_timeout(200)
                        self.check_origin()
                        if confirm.is_visible():
                            confirm.click()
                            break
        self.reached = True
        return {"dry_run": self.dry_run, "from_state": current}

    def confirm_state(self):
        state = self.read_state()
        if self.dry_run:
            self.reached = True
            return {"dry_run": True}
        self.reached = True
        if state == self.entry["desired"]:
            self.match = {"resulting_state": state}
            return self.match
        self.match = None
        return {"state": state}

    def dispatch(self, method, **params):
        if method in {"log", "signal", "query", "wait_for", "screenshot"}:
            return PostingSession.dispatch(self, method, **params)
        self.check_origin()
        if method == "state":
            return {"state": self.read_state()}
        if method == "apply":
            try:
                return self.apply()
            except SubmissionRefused:
                self.refused = True
                raise
        if method == "confirm_state":
            return self.confirm_state()
        raise ValueError("Method is outside the action plugin contract")


# ============================================================
# § 反応（対象記事内のボタン）
# ============================================================
class ReactionSession(ActionSession, ReplySession):
    verify_target = ReplySession.verify_target

    def _target_id(self):
        return self.entry["target_id"]

    def _target_url(self):
        return self.entry["target_url"]

    def _target_author(self):
        return self.entry["target_author"]

    def state_locator(self, name):
        return self._target_article().locator(self.config["selectors"][name])


# ============================================================
# § フォロー（対象本人のボタン）
# ============================================================
class FollowSession(ActionSession):
    def state_locator(self, name):
        selectors = self.config["selectors"]
        scope = self.page.locator(selectors["scope"]) if "scope" in selectors else self.page
        return scope.locator(selectors[name])

    def _state_button(self):
        suffix = "@" + self.entry["target_account"].casefold()
        matches = []
        for name in ("following", "not_following"):
            for button in self.state_locator(name).element_handles():
                label = button.get_attribute("aria-label") or ""
                if label.casefold().endswith(suffix):
                    matches.append((name, button))
        if len(matches) != 1:
            raise TargetUnavailable("Could not identify a unique follow button")
        return matches[0]

    def _read_once(self):
        return self._state_button()[0]

    def _toggle(self, name):
        current, button = self._state_button()
        if current != name:
            raise ValueError("Follow state changed before toggle")
        return button

    def _click_toggle(self, current):
        self._toggle(current).click()

    def verify_target(self):
        self.check_origin()
        account = self.entry["target_account"].casefold()
        handle = urlsplit(self.page.url).path.removeprefix("/").partition("/")[0]
        if handle.casefold() != account:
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
