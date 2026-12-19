"""CLI and ledger orchestration for saving note drafts."""
import json
import os
import re
import string
from pathlib import Path

from note_session import NoteSession
from plugin_rpc import SessionExpired, origin, run_plugin
from plugin_settings import SettingsRefused, plugin_subset
from post_cli import _settings_for_entry, _stop_expired, _write_site
from post_state import PostState, normalize_body
from posting_session import posting_page


# ============================================================
# § CLI パーサ
# ============================================================
def add_note_parser(commands):
    actions = commands.add_parser("note").add_subparsers(dest="action", required=True)
    draft = actions.add_parser("draft")
    draft.add_argument("--title", required=True)
    draft.add_argument("--body-file", required=True)
    send_parser = actions.add_parser("send")
    send_parser.add_argument("id")
    send_parser.add_argument("--dry-run", action="store_true")
    actions.add_parser("status").add_argument("--id")
    actions.add_parser("reconcile")
    actions.add_parser("halt").add_argument("--reason", default="operator request")
    actions.add_parser("resume")
    actions.add_parser("limits")


# ============================================================
# § サイト設定と下書き保存
# ============================================================
def _config(site):
    config = site["note"]
    selectors = config.get("selectors")
    required = {"title", "body", "submit", "close", "discard"}
    if not isinstance(selectors, dict) or not required.issubset(selectors):
        raise ValueError("Note configuration is missing required selectors")
    if not all(isinstance(value, str) and value.strip() for value in selectors.values()):
        raise ValueError("Note selectors must be non-empty strings")
    wait = config.get("confirmation_wait_seconds", 15)
    if type(wait) not in (int, float) or not 0 <= wait < float("inf"):
        raise ValueError("confirmation_wait_seconds must be a finite non-negative number")
    pattern = config.get("draft_url_pattern")
    try:
        if not isinstance(pattern, str) or not re.compile(pattern).groups:
            raise ValueError("draft_url_pattern requires a capture group")
    except (re.error, OverflowError) as exc:
        raise ValueError("Invalid draft_url_pattern") from exc
    template = config.get("edit_url_template")
    if not isinstance(template, str) or not any(
        field == "id" for _, field, _, _ in string.Formatter().parse(template)
    ):
        raise ValueError("edit_url_template requires {id}")
    try:
        edit_url = template.format(id="draft-key")
        home = config["home_url"]
        if not isinstance(home, str) or origin(edit_url) != origin(home):
            raise ValueError("Origin mismatch")
    except (KeyError, IndexError, AttributeError, TypeError, ValueError) as exc:
        raise ValueError("Invalid edit_url_template or home_url") from exc
    return config


def send_note(state, profile, site, entry, dry_run, account_wait, exports):
    session = None
    reserved = False
    error = None
    has_body = bool(normalize_body(entry["body"]))
    try:
        config = _config(site)
        if entry["media"] or entry["media_hashes"]:
            raise ValueError("A note draft cannot include media")
        plugin = config.get("plugin")
        local = Path(os.environ.get("TABCTL_PLUGIN_DIR", Path.home() / "local")).resolve()
        if not isinstance(plugin, str) or not plugin:
            raise ValueError("Posting configuration requires a plugin filename")
        path = (local / plugin).resolve()
        if not path.is_relative_to(local) or path.suffix != ".py" or not path.is_file():
            raise ValueError("Plugin must be a Python file inside the local plugin directory")
        settings = _settings_for_entry(state, profile, site, entry)
        with posting_page(profile) as page:
            try:
                session = NoteSession(state, page, site, entry, [], dry_run, None,
                                      account_wait, exports, settings=settings, config=config)
                session.open_editor()
                for selector in config["selectors"].values():
                    page.locator(selector).count()
                if not dry_run:
                    session.entry = state.reserve(entry["id"])
                    reserved = True
                initial = {"dry_run": dry_run, "media_count": 0, "operation": "note",
                           "targets": list(config["selectors"])}
                if settings:
                    initial["settings"] = plugin_subset(settings)
                run_plugin(path, session.dispatch, initial)
                if not session.reached or (dry_run and not session.cleaned):
                    raise RuntimeError("Plugin did not complete submit and required cleanup")
                if not dry_run and has_body and not session.match:
                    raise RuntimeError("Draft save could not be confirmed")
            except (SessionExpired, SettingsRefused):
                raise
            except Exception as exc:
                error = str(exc)
                try:
                    if session:
                        error += f" (screenshot: {session.screenshot()})"
                except Exception as shot_error:
                    error += f" (screenshot failed: {shot_error})"
    except SettingsRefused:
        raise
    except SessionExpired:
        _stop_expired(state, entry)
    except Exception as exc:
        if error is None:
            error = str(exc)

    if session and session.session_expired:
        _stop_expired(state, entry)
    if session and session.match:
        return state.transition(entry["id"], "confirmed", "confirmed", **session.match)
    if error is not None:
        if dry_run:
            state.transition(entry["id"], "planned", "dry_run_failed", error=error)
        elif session and session.attempted:
            state.transition(entry["id"], "unknown", "confirmation_pending",
                             execution_failure=not has_body or not session.extraction_failed,
                             error=error, **(session.draft_ref or {}))
        elif reserved:
            state.transition(entry["id"], "failed", error, execution_failure=not session.refused)
        raise RuntimeError(error)
    if not dry_run and session and session.reached and not has_body:
        return state.transition(entry["id"], "needs_human",
                                "Empty body prevents automatic confirmation")
    return state.transition(entry["id"], "planned", "dry_run")


# ============================================================
# § 編集 URL からの再照合
# ============================================================
def reconcile_note(state, profile, site, entries, account_wait, exports):
    results = []
    for entry in entries:
        if entry["state"] != "unknown" or entry["operation"] != "note":
            continue
        match = None
        if entry.get("status_url"):
            config = _config(site)
            settings = _settings_for_entry(state, profile, site, entry)
            try:
                with posting_page(profile) as page:
                    session = NoteSession(state, page, site, entry, [], True, None,
                                          account_wait, exports, settings=settings, config=config)
                    match = session.extract_draft_at(entry["status_url"])
            except SessionExpired:
                _stop_expired(state, entry)
        if match:
            update = state.transition(entry["id"], "confirmed", "reconciled", **match)
        else:
            update = state.transition(entry["id"], "needs_human", "no matching draft found")
        results.append(update)
    return results


# ============================================================
# § CLI 入口
# ============================================================
def run_note(args, profile, load_sites, account_wait, exports):
    state = PostState()
    name = profile["name"]
    if args.action == "draft":
        body = Path(args.body_file).read_bytes().decode("utf-8")
        entry = state.draft(profile, body, [], operation="note", title=args.title)
        print(entry["id"])
        return 0
    if args.action == "status":
        result = [entry for entry in state.entries(name) if entry["operation"] == "note"]
        if args.id:
            result = next((entry for entry in result if entry["id"] == args.id), None)
            if result is None:
                raise ValueError("Draft not found for this profile")
    elif args.action == "limits":
        result = state.limits(name)
    elif args.action in {"halt", "resume"}:
        result = state.halt(args.action == "halt", getattr(args, "reason", "operator resume"))
    else:
        try:
            with state.operation(name):
                if args.action == "send":
                    entries = [state.start(name, args.id, args.dry_run)]
                    if entries[0]["operation"] != "note":
                        raise ValueError(
                            f"Draft is a {entries[0]['operation']} draft, not a note draft")
                else:
                    entries = [entry for entry in state.entries(name)
                               if entry["state"] == "unknown"
                               and entry["operation"] == "note"]
                    if not entries:
                        print("[]")
                        return 0
                try:
                    account = profile.get("expected_account")
                    if not account or any(any(entry[key] != value for key, value in account.items())
                                          for entry in entries):
                        raise ValueError("Expected account differs from the ledger")
                    site = _write_site(load_sites, profile, "note")
                    if args.action == "send":
                        _config(site)
                except Exception as exc:
                    if args.action == "send" and args.dry_run:
                        state.transition(args.id, "planned", "dry_run_failed", error=str(exc))
                    raise
                if args.action == "send":
                    result = send_note(state, profile, site, entries[0], args.dry_run,
                                       account_wait, exports)
                else:
                    result = reconcile_note(state, profile, site, entries, account_wait, exports)
        except Exception as exc:
            raise RuntimeError(str(exc)) from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
