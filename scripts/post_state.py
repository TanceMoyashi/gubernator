"""Persistent posting state shared by all CLI processes."""
import fcntl
import hashlib
import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4


def now():
    return datetime.now(timezone.utc)


class SubmissionRefused(ValueError):
    """A prerequisite prevented a submission attempt."""


def normalize_body(body):
    return " ".join(body.split())


def body_hash(body):
    return hashlib.sha256(normalize_body(body).encode()).hexdigest()


def media_files(names):
    root = Path(os.environ.get("TABCTL_POST_MEDIA", Path.home() / "post_media")).resolve()
    if len(names) > 4:
        raise ValueError("At most four attachments are allowed")
    paths = []
    for name in names:
        relative = Path(name)
        path = (root / relative).resolve()
        if relative.is_absolute() or ".." in relative.parts or not path.is_relative_to(root):
            raise ValueError(f"Attachment must be inside post_media: {name}")
        if not path.is_file():
            raise ValueError(f"Attachment is not a file: {name}")
        paths.append(path)
    return paths


def media_hashes(paths):
    hashes = []
    for path in paths:
        with path.open("rb") as stream:
            hashes.append(hashlib.file_digest(stream, "sha256").hexdigest())
    return hashes


# ============================================================
# § 操作の同一性と試行履歴
# ============================================================
def _submission_key(entry):
    operation = entry["operation"]
    if operation == "reaction":
        return operation, entry["target_id"], entry["desired"]
    if operation == "follow":
        return operation, entry["target_account"].casefold(), entry["desired"]
    key = (operation, entry["body_hash"])
    if operation == "reply":
        return (*key, entry["reply_to_id"])
    if operation == "quote":
        return (*key, entry["quote_of_id"])
    return key


def _attempted(entry):
    return any(event["note"] in {"submit_attempted", "action_attempted"}
               for event in entry["history"])


class PostState:
    def __init__(self, directory=None, config=None, clock=now):
        self.directory = Path(directory or os.environ.get("TABCTL_STATE_DIR", Path.home() / "state"))
        config = Path(config or os.environ.get(
            "TABCTL_RATE_CONFIG", Path.home() / "config" / "rate_limits.json"))
        if not config.exists() and "TABCTL_RATE_CONFIG" not in os.environ and config == (
            Path.home() / "config" / "rate_limits.json"
        ):
            config = Path(__file__).resolve().parents[1] / "config" / "rate_limits.json"
        self.config = json.loads(config.read_text())
        self.clock = clock
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.ledger = self.directory / "posts.jsonl"
        self.halted = self.directory / "halted.json"

    @contextmanager
    def lock(self, name="post"):
        with (self.directory / (name + ".lock")).open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield

    def operation(self, profile):
        return self.lock("profile-" + hashlib.sha256(profile.encode()).hexdigest())

    def _entries(self):
        entries = {}
        if self.ledger.exists():
            with self.ledger.open() as stream:
                for line in stream:
                    entry = json.loads(line)
                    entries[entry["id"]] = entry
        return entries

    def entries(self, profile):
        with self.lock():
            return [entry for entry in self._entries().values() if entry["profile"] == profile]

    def _append(self, entry, state, note, **fields):
        stamp = self.clock().isoformat()
        entry = {
            **entry, **fields, "state": state, "note": note,
            "history": [*entry.get("history", []), {"state": state, "at": stamp, "note": note}],
        }
        with self.ledger.open("a") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        return entry

    # ============================================================
    # ============================================================
    # § 下書きの作成（全操作共通）
    # ============================================================
    def draft(self, profile, body, names, operation="post", reply_to=None, title=None,
              *, listing=None, account=None, quote_to=None, target=None, desired=None):
        if account is None:
            account = profile.get("expected_account")
        elif not isinstance(account, dict) or any(
            not isinstance(account.get(key), str) or not account[key].strip()
            for key in ("service", "account_id")
        ):
            raise ValueError("Invalid explicit posting account")
        else:
            account = {key: account[key] for key in ("service", "account_id")}
        if not account:
            raise ValueError("Posting requires an expected account")
        if operation not in {"post", "reply", "quote", "reaction", "follow",
                             "note", "listing", "igpost"}:
            raise ValueError(f"Unknown operation: {operation}")
        if operation not in self.config["defaults"]:
            raise ValueError(f"No rate limits configured for operation: {operation}")
        action = operation in {"reaction", "follow"}
        if action:
            if body or names:
                raise ValueError("Actions cannot have text or attachments")
        if operation != "listing" and listing is not None:
            raise ValueError("Only listing drafts take listing details")
        if operation == "listing" and not body.strip():
            raise ValueError("A listing requires a description")
        if not action and operation != "listing" and not body.split() and not names:
            raise ValueError("A draft needs text or an attachment")
        if reply_to is not None and operation != "reply":
            raise ValueError("Only reply drafts take a reply target")
        if quote_to is not None and operation != "quote":
            raise ValueError("Only quote drafts take a quote target")
        if not action and (target is not None or desired is not None):
            raise ValueError("Only actions take target and desired")
        fields = {}
        if operation in {"reply", "quote", "reaction", "follow"}:
            prefix, source = {"reply": ("reply_to", reply_to),
                              "quote": ("quote_of", quote_to)}.get(operation, ("target", target))
            if not isinstance(source, dict):
                raise ValueError(f"A {operation} draft requires a {operation} target")
            keys = ("account", "url") if operation == "follow" else ("id", "url", "author")
            fields = {f"{prefix}_{key}": source.get(key) for key in keys}
            if any(not isinstance(value, str) or not value for value in fields.values()):
                needs = "an account and a URL" if operation == "follow" else "an id, a URL and an author"
                raise ValueError(f"A {operation} target needs {needs}")
        if operation == "listing":
            if (not isinstance(listing, dict) or not isinstance(listing.get("title"), str)
                    or not listing["title"].strip() or type(listing.get("price")) is not int
                    or listing["price"] <= 0):
                raise ValueError("A listing requires a title and a positive integer price")
            fields = {"listing_title": listing["title"], "listing_price": listing["price"]}
        if operation == "note":
            if not isinstance(title, str) or not title.strip():
                raise ValueError("A note draft requires a nonempty title")
            if names:
                raise ValueError("A note draft cannot include media")
            fields["title"] = title
        elif title is not None:
            raise ValueError("Only note drafts take a title")
        if action:
            choices = ("liked", "unliked") if operation == "reaction" else ("following", "not_following")
            if desired not in choices:
                raise ValueError(f"Invalid desired state for {operation}")
            fields["desired"] = desired
            names, hashes = [], []
        else:
            hashes = media_hashes(media_files(names))
        with self.lock():
            return self._append({
                "id": str(uuid4()), "profile": profile["name"], **account,
                "body": body, "body_hash": body_hash(body), "media": names, "media_hashes": hashes,
                "operation": operation, **fields,
                "planned_at": self.clock().isoformat(),
                "submitted_at": None, "confirmed_at": None, "status_id": None, "status_url": None,
            }, "planned", "draft")

    def _halt_status(self):
        return json.loads(self.halted.read_text()) if self.halted.exists() else {"halted": False}

    def _set_halt(self, flag, reason):
        value = {"halted": flag, "reason": reason, "at": self.clock().isoformat()}
        staged = self.halted.with_suffix(".tmp")
        with staged.open("w") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        staged.replace(self.halted)
        return value

    def halt(self, flag, reason):
        with self.lock():
            if not flag:
                self._set_failure_count(0)
            return self._set_halt(flag, reason)

    def _assert_active(self):
        status = self._halt_status()
        if status["halted"]:
            raise SubmissionRefused(f"Posting halted: {status['reason']}")

    def _check_start(self, entry, entries):
        self._assert_active()
        if entry["state"] != "planned":
            raise ValueError(f"Draft is {entry['state']}, expected planned")
        key = _submission_key(entry)
        if any(item["profile"] == entry["profile"] and item["state"] == "unknown"
               and _submission_key(item) == key for item in entries.values()):
            raise ValueError("An unknown submission already exists for this profile and body")

    def start(self, profile, draft_id, dry_run=False):
        with self.lock():
            entries = self._entries()
            entry = entries.get(draft_id)
            if not entry or entry["profile"] != profile:
                raise ValueError("Draft not found for this profile")
            self._check_start(entry, entries)
            if not dry_run:
                self._assert_capacity(entry, entries)
            return entry

    def _usage(self, entries, profile, operation):
        current = self.clock()
        recent = [datetime.fromisoformat(item["submitted_at"]) for item in entries.values()
                  if item["profile"] == profile and item["operation"] == operation
                  and item["submitted_at"]]
        limits = {**self.config["defaults"][operation],
                  **self.config.get("profiles", {}).get(profile, {}).get(operation, {})}
        if any(type(limits.get(key)) is not int or limits[key] < 0 for key in ("hour", "day")):
            raise ValueError("Rate limits must be nonnegative integers")
        return {
            "hour": {"used": sum(current - timedelta(hours=1) < stamp for stamp in recent),
                     "limit": limits["hour"]},
            "day": {"used": sum(stamp.astimezone().date() == current.astimezone().date()
                                for stamp in recent), "limit": limits["day"]},
        }

    def limits(self, profile):
        with self.lock():
            entries = self._entries()
            return {**self._halt_status(), "profile": profile, "operations": {
                operation: self._usage(entries, profile, operation)
                for operation in self.config["defaults"]
            }}

    def _assert_capacity(self, entry, entries):
        for window, usage in self._usage(entries, entry["profile"], entry["operation"]).items():
            if usage["used"] >= usage["limit"]:
                raise ValueError(f"Rate limit reached ({window})")

    def reserve(self, draft_id):
        with self.lock():
            entries = self._entries()
            entry = entries[draft_id]
            self._check_start(entry, entries)
            self._assert_capacity(entry, entries)
            return self._append(entry, "unknown", "reserved", submitted_at=self.clock().isoformat())

    def submit_gate(self, draft_id, verify_account):
        return self._attempt_gate(draft_id, verify_account, "submit")

    def action_gate(self, draft_id, verify):
        return self._attempt_gate(draft_id, verify, "action")

    @contextmanager
    def _attempt_gate(self, draft_id, verify, kind):
        with self.lock():
            self._assert_active()
            entry = self._entries()[draft_id]
            if entry["state"] != "unknown" or not entry["submitted_at"]:
                raise ValueError(f"{kind.title()} requires a reserved unknown entry")
            if _attempted(entry):
                raise ValueError(f"{kind.title()} already attempted")
            verify()
            self._append(entry, "unknown", f"{kind}_attempted")
            yield

    def confirmed_status_ids(self, draft_id):
        with self.lock():
            return self._confirmed_status_ids(self._entries(), draft_id)

    @staticmethod
    def _confirmed_status_ids(entries, draft_id):
        service = entries[draft_id]["service"]
        return {str(item["status_id"]) for item in entries.values()
                if item["id"] != draft_id and item["service"] == service
                and item["state"] == "confirmed"
                and item["status_id"] is not None}

    def note_settings(self, draft_id, service, sha256):
        with self.lock():
            entry = self._entries()[draft_id]
            return self._append(entry, entry["state"], "settings_used",
                                settings_service=service, settings_sha256=sha256)

    def record_session_expired(self, draft_id):
        with self.lock():
            entries = self._entries()
            entry = entries[draft_id]
            if entry["state"] == "unknown":
                return self._transition(entries, draft_id, "needs_human", "session_expired")
            return self._append(entry, entry["state"], "session_expired")

    def transition(self, draft_id, target, note, *, execution_failure=False, **fields):
        with self.lock():
            return self._transition(self._entries(), draft_id, target, note,
                                    execution_failure=execution_failure, **fields)

    def _transition(self, entries, draft_id, target, note, *, execution_failure=False, **fields):
        entry = entries[draft_id]
        transitions = {"planned": {"planned", "failed"},
                       "unknown": {"unknown", "confirmed", "needs_human", "failed"}}
        if note == "already_satisfied" and entry["operation"] in {"reaction", "follow"}:
            transitions["planned"].add("confirmed")
        if target not in transitions.get(entry["state"], set()):
            raise ValueError(f"Invalid ledger transition: {entry['state']} -> {target}")
        if target == "failed" and _attempted(entry):
            raise ValueError("An attempted submission must be reconciled")
        if target == "confirmed":
            if str(fields.get("status_id")) in self._confirmed_status_ids(entries, draft_id):
                raise ValueError("Post ID already confirmed for another entry")
            fields["confirmed_at"] = self.clock().isoformat()
        updated = self._append(entry, target, note, **fields)
        if execution_failure and entry["state"] == "unknown" and entry["submitted_at"]:
            self._record_failure()
        elif target == "confirmed" and note == "confirmed":
            self._set_failure_count(0)
        return updated

    def _set_failure_count(self, count):
        path = self.directory / "failures.json"
        staged = path.with_suffix(".tmp")
        with staged.open("w") as stream:
            json.dump(count, stream)
            stream.flush()
            os.fsync(stream.fileno())
        staged.replace(path)

    def _record_failure(self):
        path = self.directory / "failures.json"
        count = (json.loads(path.read_text()) if path.exists() else 0) + 1
        self._set_failure_count(count)
        if count >= self.config["consecutive_failures"] and not self._halt_status()["halted"]:
            self._set_halt(True, f"{count} consecutive posting failures")


RECONCILE_PAST_MINUTES = 2


def match_post(entry, items, minutes, excluded_ids=()):
    if not normalize_body(entry["body"]):
        return None
    submitted = datetime.fromisoformat(entry["submitted_at"])
    account = entry["account_id"].removeprefix("@").casefold()
    for item in items:
        author = item.get("author")
        if (not isinstance(author, str) or author.removeprefix("@").casefold() != account
                or item.get("author_matches") is False or not item.get("id") or not item.get("url")
                or str(item["id"]) in excluded_ids):
            continue
        try:
            stamp = datetime.fromisoformat(item.get("time", ""))
        except (TypeError, ValueError):
            continue
        if (stamp.tzinfo is not None
                and submitted - timedelta(minutes=RECONCILE_PAST_MINUTES) <= stamp
                <= submitted + timedelta(minutes=minutes)
                and body_hash(item.get("text", "")) == entry["body_hash"]):
            return {"status_id": item["id"], "status_url": item["url"]}
    return None
