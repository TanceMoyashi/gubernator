"""Listing draft orchestration.

Responsibilities: register listing actions, check the draft and plugin,
and record the outcome of a dry run without reserving capacity.
Public surface: add_listing_parser, run_listing.
Dependencies: listing_session, plugin_rpc, plugin_settings, post_cli, post_state.
"""
import json
import os
from pathlib import Path

from listing_session import ListingSession, posting_page
from plugin_rpc import SessionExpired, run_plugin
from plugin_settings import SettingsRefused, plugin_subset
from post_state import PostState, media_files, media_hashes


# ============================================================
# § CLI パーサ
# ============================================================
def add_listing_parser(commands):
    actions = commands.add_parser("listing").add_subparsers(dest="action", required=True)
    draft = actions.add_parser("draft")
    draft.add_argument("--title", required=True)
    draft.add_argument("--description", required=True)
    draft.add_argument("--price", type=int, required=True)
    draft.add_argument("--media", default="")
    send = actions.add_parser("send")
    send.add_argument("id")
    send.add_argument("--dry-run", action="store_true")
    actions.add_parser("status").add_argument("--id")
    actions.add_parser("halt").add_argument("--reason", default="operator request")
    actions.add_parser("resume")
    actions.add_parser("limits")


# ============================================================
# § 設定ファイルとセッション切れの接続
# ============================================================
from post_cli import _settings_for_entry, _stop_expired, _write_site


# ============================================================
# § 送信（dry-run）の統括
# ============================================================
def _send(state, profile, entry, load_sites, account_wait, exports):
    session = None
    try:
        site = _write_site(load_sites, profile, "listing")
        if any(entry.get(k) != v for k, v in profile["expected_account"].items()):
            raise ValueError("Expected account differs from the ledger")
        config = site.get("listing")
        if not isinstance(config, dict):
            raise ValueError("Listing configuration must be a dictionary")
        if not isinstance(config.get("sell_url"), str) or not config["sell_url"].strip():
            raise ValueError("Listing configuration requires a non-empty sell_url")
        if not isinstance(config.get("selectors"), dict):
            raise ValueError("Listing selectors must be a dictionary")
        settings = _settings_for_entry(state, profile, site, entry)
        paths = media_files(entry["media"])
        if media_hashes(paths) != entry["media_hashes"]:
            raise ValueError("Attachment contents differ from the draft")
        required = {"title", "description", "price"}
        if paths:
            required.add("media")
        if not required.issubset(config["selectors"]):
            raise ValueError("Listing configuration is missing required selectors")
        local = Path(os.environ.get("TABCTL_PLUGIN_DIR", Path.home() / "local")).resolve()
        plugin = config.get("plugin")
        if not isinstance(plugin, str) or not plugin:
            raise ValueError("Listing configuration requires a plugin filename")
        path = (local / plugin).resolve()
        if not path.is_relative_to(local) or path.suffix != ".py" or not path.is_file():
            raise ValueError("Plugin must be a Python file inside the local plugin directory")
        initial = {"dry_run": True, "media_count": len(paths),
                   "targets": list(config["selectors"]), "operation": "listing"}
        if settings:
            initial["settings"] = plugin_subset(settings)
        with posting_page(profile) as page:
            session = ListingSession(state, page, site, entry, paths, exports, account_wait,
                                     settings=settings)
            session.open_sell()
            run_plugin(path, session.dispatch, initial)
            if not session.verified:
                raise RuntimeError("Plugin did not verify the listing form")
    except SessionExpired:
        _stop_expired(state, entry)
    except SettingsRefused:
        raise
    except Exception as exc:
        if session and session.session_expired:
            _stop_expired(state, entry)
        state.transition(entry["id"], "planned", "dry_run_failed", error=str(exc))
        raise
    return state.transition(entry["id"], "planned", "dry_run")


# ============================================================
# § サイト解決と CLI 入口
# ============================================================
def run_listing(args, profile, load_sites, account_wait, exports):
    if args.action == "send" and not args.dry_run:
        raise ValueError("Listing submission (final) is not implemented; use --dry-run")
    state = PostState()
    name = profile["name"]
    if args.action == "draft":
        media = args.media.split(",") if args.media else []
        entry = state.draft(profile, args.description, media, operation="listing",
                            listing={"title": args.title, "price": args.price})
        print(entry["id"])
        return 0
    if args.action == "status":
        result = [e for e in state.entries(name) if e["operation"] == "listing"]
        if args.id:
            result = next((e for e in result if e["id"] == args.id), None)
            if result is None:
                raise ValueError("Draft not found for this profile")
    elif args.action == "limits":
        result = state.limits(name)
    elif args.action in {"halt", "resume"}:
        result = state.halt(args.action == "halt", getattr(args, "reason", "operator resume"))
    elif args.action == "send":
        try:
            with state.operation(name):
                entry = state.start(name, args.id, dry_run=True)
                if entry["operation"] != "listing":
                    raise ValueError("Expected a listing draft")
                result = _send(state, profile, entry, load_sites, account_wait, exports)
        except (SessionExpired, SettingsRefused):
            raise
        except Exception as exc:
            raise RuntimeError(str(exc)) from exc
    else:
        raise ValueError("Unknown listing action")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
