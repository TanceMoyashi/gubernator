"""DOM operations and confirmation for note drafts."""
import re
import time
from urllib.parse import urlsplit

from post_state import normalize_body
from posting_session import PostingSession


# ============================================================
# § エディタの入力と送信前の照合
# ============================================================
class NoteSession(PostingSession):
    draft_ref = None

    def open_editor(self):
        self.open_home()

    def title_text(self):
        text = self.locator("title").evaluate(
            '(element) => element.value ?? element.innerText ?? ""'
        )
        return "" if text is None else text

    def _title_matches(self):
        try:
            title = self.title_text()
        except Exception:
            return False
        return normalize_body(title) == normalize_body(self.entry["title"])

    def verify_composition(self):
        super().verify_composition()
        if not self._title_matches():
            raise ValueError("Editor title differs from the draft")

    def _fill_body(self):
        if normalize_body(self.body_text()):
            raise ValueError("Editor already contains text")
        element = self.locator("body").element_handle()
        for submit in self.page.locator(self.config["selectors"]["submit"]).element_handles():
            if element.evaluate(
                "(target, submit) => target.contains(submit) || submit.contains(target)",
                submit,
            ):
                raise ValueError("Click target overlaps the submit control")
        element.click()
        body = self.entry["body"].replace("\r\n", "\n")
        paragraphs = [part for part in re.split(r"\n(?:[ \t]*\n)+", body) if part.strip()]
        for index, paragraph in enumerate(paragraphs):
            if index:
                self.page.keyboard.press("Enter")
            self.page.keyboard.insert_text(paragraph)

    # ============================================================
    # § 保存後のキー捕捉と再照合
    # ============================================================
    def _key(self, url):
        match = re.search(self.config["draft_url_pattern"], urlsplit(url).path)
        return match.group(1) if match else None

    def _reference(self, key):
        return {"status_id": key, "status_url": self.config["edit_url_template"].format(id=key)}

    def extract_draft(self):
        if not self.reached or self.dry_run:
            raise ValueError("Confirmation requires a real submit")
        if not normalize_body(self.entry["body"]):
            return None
        deadline = time.monotonic() + self.config.get("confirmation_wait_seconds", 15)
        while True:
            self.check_session()
            self.check_origin()
            key = self._key(self.page.url)
            if key:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Draft URL did not appear after save")
            self.page.wait_for_timeout(min(500, remaining * 1000))
        self.draft_ref = self._reference(key)
        if key in self.state.confirmed_status_ids(self.entry["id"]):
            raise ValueError("Draft key is already confirmed")
        if not self._title_matches():
            raise ValueError("Saved title differs from the draft")
        self.check_origin()
        if self._key(self.page.url) != key:
            raise ValueError("Draft URL changed during confirmation")
        self.match = self.draft_ref
        return self.match

    def extract_draft_at(self, url):
        key = self._key(url)
        if not key or self.entry.get("status_id") not in (None, key):
            return None
        if key in self.state.confirmed_status_ids(self.entry["id"]):
            return None
        self.navigate(url)
        self.verify_account()
        deadline = time.monotonic() + self.config.get("confirmation_wait_seconds", 15)
        while True:
            self.check_session()
            self.check_origin()
            if self._key(self.page.url) == key and self._title_matches():
                self.check_origin()
                if self._key(self.page.url) == key:
                    return self._reference(key)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self.page.wait_for_timeout(min(500, remaining * 1000))

    # ============================================================
    # § プラグイン RPC
    # ============================================================
    def dispatch(self, method, **params):
        if method in {"navigate", "extract_profile", "attach_file"}:
            raise ValueError(f"Unavailable note primitive: {method}")
        if method not in {"fill_title", "fill", "extract_draft"}:
            return super().dispatch(method, **params)
        self.check_origin()
        if method == "extract_draft":
            return self.extract_draft()
        if self.reached:
            raise ValueError("Cannot fill after submit")
        if method == "fill_title":
            if normalize_body(self.title_text()):
                raise ValueError("Editor already contains a title")
            self.locator("title").fill(self.entry["title"])
        else:
            self._fill_body()
