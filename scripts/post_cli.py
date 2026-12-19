"""Write-operation orchestration: CLI, send/reconcile flow, target parsing.

Responsibilities: the tabctl subcommands for post, reply and quote, running a
send end to end (plugin resolution, settings, reservation, plugin run,
ledger transitions), reconciliation of unknown entries, and normalizing
reply targets. The browser work itself lives in posting_session, the
plugin transport in plugin_rpc, the ledger in post_state.
Public surface: add_post_parser, add_reply_parser, add_quote_parser, add_igpost_parser,
run_post, send, reconcile, parse_reply_target. PostingSession, IgPostSession,
ReplySession, QuoteSession, posting_page
and run_plugin are re-exported for compatibility (tests patch them here).
Dependencies: mastodon_session, plugin_rpc, posting_session, plugin_settings, post_state.
"""
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from browser_profiles import expected_accounts
from bluesky_session import BlueskyPostSession, BlueskyReplySession
from mastodon_session import MastodonPostSession, MastodonReplySession
from plugin_rpc import SessionExpired, origin, run_plugin
from plugin_settings import SettingsRefused, load_plugin_settings, plugin_subset
from post_state import PostState, media_files, media_hashes, normalize_body
from posting_session import (
    PostingSession, IgPostSession, ReplySession, QuoteSession, TargetUnavailable,
    posting_page, session_check_js,
)

__all__ = [
    "add_post_parser", "add_igpost_parser", "add_reply_parser", "add_quote_parser",
    "run_post", "send", "reconcile",
    "parse_reply_target", "PostingSession", "IgPostSession", "ReplySession", "QuoteSession", "posting_page",
    "run_plugin",
]


# ============================================================
# § CLI パーサ（post / reply / quote 共通の形）
# ============================================================
def _add_write_parser(commands, name, reply=False):
    actions = commands.add_parser(name).add_subparsers(dest="action", required=True)
    draft = actions.add_parser("draft")
    draft.add_argument("--service")
    if reply or name == "quote":
        draft.add_argument("--target", required=True,
                           help="status URL of the target post, or its bare ID")
        draft.add_argument("--author", help="author of the target post (needed with a bare ID)")
    draft.add_argument("--text", required=True)
    draft.add_argument("--media", default="")
    send_parser = actions.add_parser("send")
    send_parser.add_argument("id")
    send_parser.add_argument("--dry-run", action="store_true")
    actions.add_parser("status").add_argument("--id")
    actions.add_parser("reconcile")
    actions.add_parser("halt").add_argument("--reason", default="operator request")
    actions.add_parser("resume")
    actions.add_parser("limits")


def add_post_parser(commands):
    _add_write_parser(commands, "post")


def add_igpost_parser(commands):
    _add_write_parser(commands, "igpost")


def add_reply_parser(commands):
    _add_write_parser(commands, "reply", reply=True)


def add_quote_parser(commands):
    _add_write_parser(commands, "quote")


# ============================================================
# § 設定ファイルとセッション切れの接続
# ============================================================
def _settings_for_entry(state, profile, site, entry):
    settings = load_plugin_settings(profile, service=entry["service"])
    if settings:
        session_check_js(site, settings)
        state.note_settings(entry["id"], settings["service"], settings["sha256"])
    return settings


def _stop_expired(state, entry):
    message = f"Session expired for {entry['profile']} ({entry['service']}). Manual login required."
    print(message, file=sys.stderr)
    state.halt(True, "session_expired")
    state.record_session_expired(entry["id"])
    raise SessionExpired(message)


# ============================================================
# § 送信と照合の統括（post / reply / quote 共通フレーム）
# ============================================================
def _plugin_path(config):
    plugin = config.get("plugin")
    local = Path(os.environ.get("TABCTL_PLUGIN_DIR", Path.home() / "local")).resolve()
    if not isinstance(plugin, str) or not plugin:
        raise ValueError("Posting configuration requires a plugin filename")
    path = (local / plugin).resolve()
    if not path.is_relative_to(local) or path.suffix != ".py" or not path.is_file():
        raise ValueError("Plugin must be a Python file inside the local plugin directory")
    return path


def send(state, profile, site, entry, dry_run, extractor, account_wait, exports,
         operation="post"):
    session = None
    reserved = False
    error = None
    can_confirm = operation == "igpost" or bool(normalize_body(entry["body"]))
    try:
        config = site[operation]
        path = _plugin_path(config)
        settings = _settings_for_entry(state, profile, site, entry)
        paths = media_files(entry["media"])
        if media_hashes(paths) != entry["media_hashes"]:
            raise ValueError("Attachment contents differ from the draft")
        with posting_page(profile) as page:
            try:
                session_class = {"reply": ReplySession, "igpost": IgPostSession,
                                 "quote": QuoteSession}.get(
                    operation, PostingSession)
                if entry["service"] == "mastodon" and operation in {"post", "reply"}:
                    session_class = MastodonPostSession if operation == "post" else MastodonReplySession
                if entry["service"] == "bluesky" and operation in {"post", "reply"}:
                    session_class = BlueskyPostSession if operation == "post" else BlueskyReplySession
                session = session_class(state, page, site, entry, paths, dry_run, extractor,
                                        account_wait, exports, settings=settings, config=config)
                if operation in {"reply", "quote"}:
                    session.open_target()
                else:
                    session.open_home()
                selectors = session.config["selectors"]
                required = {"composer", "body", "submit", "close"}
                if operation == "post":
                    required.add("profile_link")
                elif operation == "igpost":
                    required.add("next")
                elif operation == "quote":
                    required.update(("quote_menu", "profile_link"))
                if paths:
                    required.update(("media", "media_ready"))
                if not required.issubset(selectors):
                    raise ValueError("Posting configuration is missing required selectors")
                for selector in selectors.values():
                    page.locator(selector).count()
                if not dry_run:
                    session.entry = state.reserve(entry["id"])
                    reserved = True
                initial = {"dry_run": dry_run, "media_count": len(paths),
                           "targets": list(config["selectors"])}
                if operation != "post":
                    # The post handshake stays byte-identical to its baseline;
                    # only newer operation types announce themselves.
                    initial["operation"] = operation
                if settings:
                    initial["settings"] = plugin_subset(settings)
                run_plugin(path, session.dispatch, initial)
                if not session.reached or (dry_run and not session.cleaned):
                    raise RuntimeError("Plugin did not complete submit and required cleanup")
                if not dry_run and can_confirm and not session.match:
                    raise RuntimeError("Post could not be confirmed" if operation == "post"
                                       else "Submission could not be confirmed")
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
                             execution_failure=not can_confirm or not session.extraction_failed, error=error)
        elif reserved:
            state.transition(entry["id"], "failed", error, execution_failure=not session.refused)
        raise RuntimeError(error)
    if not dry_run and session and session.reached and not can_confirm:
        return state.transition(entry["id"], "needs_human",
                                "Empty body prevents automatic confirmation")
    return state.transition(entry["id"], "planned", "dry_run")


def reconcile(state, profile, site, entries, extractor, account_wait, exports,
              operation="post"):
    results = []
    for entry in entries:
        if entry["state"] != "unknown" or entry["operation"] != operation:
            continue
        settings = _settings_for_entry(state, profile, site, entry)
        try:
            with posting_page(profile) as page:
                if operation == "reply":
                    session_class = MastodonReplySession if entry["service"] == "mastodon" else ReplySession
                    if entry["service"] == "bluesky":
                        session_class = BlueskyReplySession
                    session = session_class(state, page, site, entry, [], True, extractor,
                                            account_wait, exports, settings=settings, config=site["reply"])
                    session.open_target()
                    match = session.extract_conversation()
                else:
                    session_class = {"igpost": IgPostSession,
                                     "quote": QuoteSession}.get(operation, PostingSession)
                    if entry["service"] == "mastodon" and operation == "post":
                        session_class = MastodonPostSession
                    if entry["service"] == "bluesky" and operation == "post":
                        session_class = BlueskyPostSession
                    options = ({"config": site[operation]}
                               if operation in {"igpost", "quote"} else {})
                    session = session_class(state, page, site, entry, [], True, extractor,
                                            account_wait, exports, settings=settings, **options)
                    session.open_home()
                    match = session.extract_profile()
        except SessionExpired:
            _stop_expired(state, entry)
        except TargetUnavailable as exc:
            # A deleted or changed target must not block the entries behind
            # it; park this one for a human and keep reconciling. Other
            # failures (connection, account, configuration) propagate and
            # leave the entry unknown.
            results.append(state.transition(entry["id"], "needs_human",
                                            "target_unavailable", error=str(exc)))
            continue
        if match:
            update = state.transition(entry["id"], "confirmed", "reconciled", **match)
        else:
            update = state.transition(entry["id"], "needs_human", "no matching post found")
        results.append(update)
    return results


# ============================================================
# § リプライ対象指定の正規化（URL／ID → id・URL・著者）
# ============================================================
def parse_reply_target(site, target, author=None, section="reply"):
    """Normalize a reply target into {"id", "url", "author"} for the ledger.

    Accepts a status URL (the ID comes from the site's id_pattern and the
    author from the path segment in front of it) or a bare status ID, which
    needs an explicit author and the site's reply.target_url_template.
    """
    if author:
        author = author.removeprefix("@")
    if target.isdigit() or (site.get("id_bare_pattern") and re.fullmatch(site["id_bare_pattern"], target)):
        if not author:
            raise ValueError("A bare status ID requires --author")
        template = site[section].get("target_url_template")
        if not template:
            raise ValueError("A bare status ID requires a full target URL for this site")
        url = template.format(author=author, id=target)
        if origin(url) != origin(site[section]["home_url"]):
            raise ValueError("Reply target URL is outside the site's origin")
        return {"id": target, "author": author, "url": url}
    parsed = urlsplit(target)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username:
        raise ValueError(f"Invalid reply target URL: {target}")
    if origin(target) != origin(site[section]["home_url"]):
        raise ValueError("Reply target URL is outside the site's origin")
    pattern = site.get("id_pattern")
    match = re.search(pattern, parsed.path) if pattern else None
    if not match:
        raise ValueError("Reply target URL does not contain a status ID")
    derived = parsed.path[:match.start()].rstrip("/").rsplit("/", 1)[-1].removeprefix("@")
    if author and derived and author.casefold() != derived.casefold():
        raise ValueError("Reply target author disagrees with the target URL")
    author = author or derived
    if not author:
        raise ValueError("Could not determine the reply target author; pass --author")
    url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))
    return {"id": match.group(1), "author": author, "url": url}


# ============================================================
# § サイト解決と CLI 入口
# ============================================================
def _write_site(load_sites, profile, operation):
    account = profile.get("expected_account")
    if not account:
        raise ValueError("Posting requires an expected account")
    sites = [site for site in load_sites() if site.get(operation)
             and site.get("account_check", {}).get("service") == account["service"]]
    if len(sites) != 1:
        if operation == "post":
            raise ValueError("Expected exactly one posting site with a matching account check")
        raise ValueError(f"Expected exactly one {operation} site with a matching account check")
    return sites[0]


def _write_site_account(load_sites, profile, operation, service=None):
    accounts = expected_accounts(profile)
    if service is not None:
        accounts = [account for account in accounts if account["service"] == service]
    if not accounts:
        raise ValueError("Posting requires an expected account")
    sites = [(site, account) for site in load_sites() for account in accounts
             if site.get(operation)
             and site.get("account_check", {}).get("service") == account["service"]]
    if service is None and len(sites) > 1:
        sites = [pair for pair in sites if pair[1] == profile.get("expected_account")]
    if len(sites) != 1:
        if operation == "post":
            raise ValueError("Expected exactly one posting site with a matching account check")
        raise ValueError(f"Expected exactly one {operation} site with a matching account check")
    return sites[0]


def _write_groups(entries, profile, load_sites, operation, extraction_script):
    groups = {}
    accounts = expected_accounts(profile)
    for entry in entries:
        key = (entry["service"], entry["account_id"])
        groups.setdefault(key, []).append(entry)

    prepared = []
    for (service, account_id), group in groups.items():
        account = {"service": service, "account_id": account_id}
        if account not in accounts:
            raise ValueError("Expected account differs from the ledger")
        site, _ = _write_site_account(load_sites, {"expected_account": account}, operation)
        extractor = None
        if operation not in {"igpost", "follow"}:
            required = ("item_selector", "text_selector", "author_selector",
                        "id_link_selector", "id_pattern")
            if not all(site.get(key) for key in required):
                raise ValueError("Posting site requires author, text and permalink extraction settings")
            extractor = extraction_script(site)
        prepared.append((site, group, extractor))
    return prepared


def run_post(args, profile, load_sites, extraction_script, account_wait, exports):
    operation = getattr(args, "command", "post")
    state = PostState()
    name = profile["name"]
    if args.action == "draft":
        service = getattr(args, "service", None)
        media = args.media.split(",") if args.media else []
        if operation == "quote":
            site, account = _write_site_account(load_sites, profile, operation, service)
            quote_to = parse_reply_target(site, args.target, args.author, section="quote")
            entry = state.draft(profile, args.text, media, operation="quote",
                                quote_to=quote_to, account=account)
        elif operation == "reply":
            site, account = _write_site_account(load_sites, profile, operation, service)
            reply_to = parse_reply_target(site, args.target, args.author)
            entry = state.draft(profile, args.text, media,
                                operation="reply", reply_to=reply_to, account=account)
        elif operation == "igpost":
            _, account = _write_site_account(load_sites, profile, operation, service)
            if not media:
                raise ValueError("An igpost draft requires media")
            entry = state.draft(profile, args.text, media, operation=operation, account=account)
        else:
            account = None
            if service is not None:
                _, account = _write_site_account(load_sites, profile, operation, service)
            entry = state.draft(profile, args.text, media, account=account)
        print(entry["id"])
        return 0
    if args.action == "status":
        result = [entry for entry in state.entries(name) if entry["operation"] == operation]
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
                    if entries[0]["operation"] != operation:
                        raise ValueError(
                            f"Draft is a {entries[0]['operation']} draft, not a {operation} draft")
                else:
                    entries = [entry for entry in state.entries(name)
                               if entry["state"] == "unknown"
                               and entry["operation"] == operation]
                    if not entries:
                        print("[]")
                        return 0
                try:
                    groups = _write_groups(entries, profile, load_sites, operation, extraction_script)
                except Exception as exc:
                    if args.action == "send" and args.dry_run:
                        state.transition(args.id, "planned", "dry_run_failed", error=str(exc))
                    raise
                if args.action == "send":
                    (site, entries, extractor), = groups
                    result = send(state, profile, site, entries[0], args.dry_run, extractor,
                                  account_wait, exports, operation=operation)
                else:
                    result = []
                    for site, group, extractor in groups:
                        result.extend(reconcile(
                            state, profile, site, group, extractor, account_wait, exports,
                            operation=operation))
        except Exception as exc:
            raise RuntimeError(str(exc)) from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
