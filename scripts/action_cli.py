"""Command line and orchestration for reactions and follows.

Responsibilities: normalize targets, manage reservations, run plugins and reconcile.
Public surface: add_action_parsers, run_action, send_action, reconcile_action, parse_follow_target.
Dependencies: mastodon_session, action_session, post_cli, posting_session, plugin_rpc, plugin_settings, post_state.
"""
import json
from urllib.parse import urlsplit

from action_session import FollowSession, ReactionSession, TargetUnavailable
from bluesky_session import BlueskyFollowSession, BlueskyReactionSession
from mastodon_session import MastodonFollowSession, MastodonReactionSession
from plugin_rpc import SessionExpired, origin, run_plugin
from plugin_settings import SettingsRefused, plugin_subset
from post_cli import (_plugin_path, _settings_for_entry, _stop_expired, _write_groups,
                      _write_site_account, parse_reply_target)
from post_state import PostState
from posting_session import posting_page

__all__ = ["add_action_parsers", "run_action", "send_action", "reconcile_action", "parse_follow_target"]


# ============================================================
# § CLI パーサと対象の正規化
# ============================================================
def add_action_parsers(commands):
    for name, choices in (("reaction", ["liked", "unliked"]), ("follow", ["following", "not_following"])):
        actions = commands.add_parser(name).add_subparsers(dest="action", required=True)
        draft = actions.add_parser("draft")
        draft.add_argument("--service")
        draft.add_argument("--target", required=True)
        if name == "reaction":
            draft.add_argument("--author")
        draft.add_argument("--state", choices=choices, required=True)
        send = actions.add_parser("send")
        send.add_argument("id")
        send.add_argument("--dry-run", action="store_true")
        actions.add_parser("status").add_argument("--id")
        actions.add_parser("reconcile")
        actions.add_parser("halt").add_argument("--reason", default="operator request")
        actions.add_parser("resume")
        actions.add_parser("limits")


def parse_follow_target(site, target):
    config = site["follow"]
    expected = origin(config["home_url"])
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc:
        if parsed.username is not None or origin(target) != expected:
            raise ValueError("Follow target URL is outside the site's origin")
        handle = parsed.path.removeprefix("/").removesuffix("/")
        if site.get("account_check", {}).get("service") == "bluesky":
            if not handle.startswith("profile/"):
                raise ValueError("Invalid Bluesky profile URL")
            handle = handle.removeprefix("profile/")
        else:
            handle = handle.removeprefix("@")
    else:
        handle = target.removeprefix("@")
    if not handle or any(ch in handle for ch in "/?#@") or any(ch.isspace() for ch in handle):
        raise ValueError("Invalid follow handle")
    url = config["profile_url_template"].format(account=handle)
    if origin(url) != expected:
        raise ValueError("Profile URL is outside the site's origin")
    return {"account": handle, "url": url}


# ============================================================
# § 送信と照合
# ============================================================
def _session(state, page, site, entry, dry_run, extractor, account_wait, exports, settings, operation):
    cls = {"reaction": ReactionSession, "follow": FollowSession}[operation]
    if entry["service"] == "mastodon":
        cls = {"reaction": MastodonReactionSession, "follow": MastodonFollowSession}[operation]
    if entry["service"] == "bluesky":
        cls = {"reaction": BlueskyReactionSession, "follow": BlueskyFollowSession}[operation]
    return cls(state, page, site, entry, [], dry_run, extractor, account_wait, exports,
               settings=settings, config=site[operation])


def send_action(state, profile, site, entry, dry_run, extractor, account_wait, exports, operation):
    session = None
    reserved = False
    error = None
    try:
        config = site[operation]
        path = _plugin_path(config)
        settings = _settings_for_entry(state, profile, site, entry)
        with posting_page(profile) as page:
            try:
                session = _session(state, page, site, entry, dry_run, extractor, account_wait,
                                   exports, settings, operation)
                session.open_target()
                for selector in config["selectors"].values():
                    page.locator(selector).count()
                if not dry_run:
                    if session.initial_state == entry["desired"]:
                        return state.transition(entry["id"], "confirmed", "already_satisfied",
                                                resulting_state=entry["desired"])
                    session.entry = state.reserve(entry["id"])
                    reserved = True
                initial = {"dry_run": dry_run, "operation": operation, "desired": entry["desired"],
                           "targets": list(config["selectors"])}
                if settings:
                    initial["settings"] = plugin_subset(settings)
                run_plugin(path, session.dispatch, initial)
                if not session.reached:
                    raise RuntimeError("Plugin did not complete the state change and verification")
                if not dry_run and not session.match:
                    raise RuntimeError("Resulting state could not be confirmed")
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
    if session and session.reached and session.match:
        return state.transition(entry["id"], "confirmed", "confirmed", **session.match)
    if error is not None:
        if dry_run:
            state.transition(entry["id"], "planned", "dry_run_failed", error=error)
        elif session and session.attempted:
            state.transition(entry["id"], "unknown", "confirmation_pending",
                             execution_failure=True, error=error)
        elif reserved:
            state.transition(entry["id"], "failed", error, execution_failure=not session.refused)
        raise RuntimeError(error)
    return state.transition(entry["id"], "planned", "dry_run")


def reconcile_action(state, profile, site, entries, extractor, account_wait, exports, operation):
    results = []
    for entry in entries:
        if entry["state"] != "unknown" or entry["operation"] != operation:
            continue
        settings = _settings_for_entry(state, profile, site, entry)
        try:
            with posting_page(profile) as page:
                session = _session(state, page, site, entry, True, extractor, account_wait,
                                   exports, settings, operation)
                session.open_target()
                current = session.read_state()
        except SessionExpired:
            _stop_expired(state, entry)
        except TargetUnavailable as exc:
            results.append(state.transition(entry["id"], "needs_human",
                                            "target_unavailable", error=str(exc)))
            continue
        if current == entry["desired"]:
            update = state.transition(entry["id"], "confirmed", "reconciled", resulting_state=current)
        else:
            update = state.transition(entry["id"], "needs_human", "desired state not present")
        results.append(update)
    return results


# ============================================================
# § CLI 入口
# ============================================================
def run_action(args, profile, load_sites, extraction_script, account_wait, exports):
    operation = args.command
    state = PostState()
    name = profile["name"]
    if args.action == "draft":
        service = getattr(args, "service", None)
        site, account = _write_site_account(load_sites, profile, operation, service)
        if operation == "reaction":
            target = parse_reply_target(site, args.target, args.author, section="reaction")
        else:
            target = parse_follow_target(site, args.target)
        entry = state.draft(profile, "", [], operation=operation, target=target,
                            desired=args.state, account=account)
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
                    result = send_action(state, profile, site, entries[0], args.dry_run, extractor,
                                         account_wait, exports, operation=operation)
                else:
                    result = []
                    for site, group, extractor in groups:
                        result.extend(reconcile_action(
                            state, profile, site, group, extractor, account_wait, exports,
                            operation=operation))
        except Exception as exc:
            raise RuntimeError(str(exc)) from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
