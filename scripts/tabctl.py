#!/usr/bin/env python3
"""tabctl - CDP 常駐ブラウザを操作する小さな CLI（汎用タブ操作基盤）。

共通オプション: --profile <名前>（既定は登録表の先頭）

サブコマンド:
  list                 開いているタブの一覧 (title / url)
  open <url>           新しいタブで URL を開く（空タブがあれば再利用）
  activate [filter]    一致するタブを前面化
  extract [filter]     一致するタブの内容を Markdown 抽出して exports へ保存
    --scroll [--max-scrolls N] [--baseline ID]  スクロール抽出と基準 ID の更新
    --all [--stall N] [--max-scrolls N] [--max-items N] [--baseline ID]  全件収集
  shot [path] [filter] 一致するタブのスクリーンショットを PNG 保存
                       (exports 配下、既定は shot_<日時>.png)
    --full [--max-height PX] [--max-shots N] [--sticky-top PX]  スライド撮影
  search "<クエリ>"    ログイン済みプロファイルでサイト内検索し結果を JSON で返す
                       （読み取り専用、書き込み系の台帳・レート枠とは無関係）
    --limit N [--live] [--max-scrolls N]

抽出は2段構え: ローカル設定 (~/local/site_profiles.json) に現在の URL へ
一致するプロファイルがあれば、そのセレクタで要素単位に抽出する。
なければページ全体のテキストにフォールバックする。
サイト固有のセレクタはこのスクリプトには書かず、ローカル設定に分離する。

open / extract / shot はサイト設定に従ってアカウントを照合する。
CDP はコンテナ内の loopback を使用する。
"""
import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from browser_profiles import DEFAULT_PORT, expected_accounts, load_browser_profiles
from plugin_settings import SettingsRefused, load_plugin_settings
from scroll_extract import (
    BASELINE_FILE, advance_baseline, collect_all, collect_scroll, load_baselines, numeric_id,
)
from slide_driver import SlideDriver, slide_settings
from slide_shot import capture_full

CDP_URL = f"http://127.0.0.1:{DEFAULT_PORT}"
HOME = Path.home()
OUT_DIR = HOME / "exports"
LOCAL_CONFIG = HOME / "local" / "site_profiles.json"

FALLBACK_ITEM_JS = "{ index: 1, time: '', text: document.body ? document.body.innerText : '' }"
FALLBACK_JS = f"() => [{FALLBACK_ITEM_JS}]"
SLIDE_FALLBACK = "サイト定義なし（汎用フォールバック）。精度が落ちる場合があります。"


def load_profiles():
    try:
        data = json.loads(LOCAL_CONFIG.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    profiles = data.get("profiles") if isinstance(data, dict) else None
    if not isinstance(profiles, list) or not all(isinstance(p, dict) for p in profiles):
        raise ValueError(f"{LOCAL_CONFIG}: profiles must be a list of objects")
    for profile in profiles:
        if "slide" in profile:
            slide_settings(profile)
        if "account_check" in profile:
            check = profile["account_check"]
            if not isinstance(check, dict) or any(
                not isinstance(check.get(key), str) or not check[key].strip()
                for key in ("service", "js")
            ):
                raise ValueError(f"{LOCAL_CONFIG}: account_check requires service and js")
        if "session_checks" in profile:
            checks = profile["session_checks"]
            if not isinstance(checks, dict) or any(
                not isinstance(value, str) or not value.strip()
                for name, js in checks.items() for value in (name, js)
            ):
                raise ValueError(f"{LOCAL_CONFIG}: session_checks requires nonempty names and JS strings")
        # The `search` section is validated by search_cli at search time
        # only, so a broken search definition cannot break the other
        # commands (post / reply / extract) that share this loader.
    return profiles


def build_extract_js(profile, *, fallback_on_empty=True):
    from search_cli import id_value_regex_js

    item_sel = json.dumps(profile["item_selector"])
    text_sel = json.dumps(profile.get("text_selector"))
    empty_result = f"[{FALLBACK_ITEM_JS}]" if fallback_on_empty else "[]"
    time_sel = json.dumps(profile.get("time_selector", "time"))
    link_sel = json.dumps(profile.get("id_link_selector"))
    id_pattern = json.dumps(profile.get("id_pattern"))
    pinned_sel = json.dumps(profile.get("pinned_selector"))
    author_sel = json.dumps(profile.get("author_selector"))
    return f"""() => {{
        const linkSelector = {link_sel};
        let pattern;
        try {{
            pattern = {id_pattern} ? new RegExp({id_pattern}) : null;
        }} catch {{
            pattern = null;
        }}
        const pinnedSelector = {pinned_sel};
        const authorSelector = {author_sel};
        const textSelector = {text_sel};
        const items = Array.from(document.querySelectorAll({item_sel}));
        if (items.length > 0) {{
            return items.map((el, idx) => {{
                const texts = Array.from(textSelector ? el.querySelectorAll(textSelector) : [])
                    .map(n => n.innerText.trim())
                    .filter(Boolean);
                const timeEl = el.querySelector({time_sel});
                const timeStr = timeEl ? (timeEl.getAttribute('datetime') || '') : '';
                const item = {{ index: idx + 1, time: timeStr, text: texts.join('\\n') }};
                if (authorSelector) {{
                    item.author = el.querySelector(authorSelector)?.innerText.trim() ?? '';
                }}
                const link = linkSelector ? el.querySelector(linkSelector) : null;
                if (link?.href) {{
                    item.url = link.href;
                    try {{
                        const url = new URL(link.href);
                        const path = url.pathname;
                        const pathMatch = pattern?.exec(path);
                        const match = pathMatch ?? pattern?.exec(url.href);
                        if ({id_value_regex_js(profile)}.test(match?.[1] ?? '')) {{
                            item.id = match[1];
                            if (authorSelector) {{
                                const author = item.author;
                                const pathStart = url.href.indexOf(path, url.origin.length);
                                const offset = pathMatch ? match.index : match.index - pathStart;
                                let accountPart;
                                if (offset > 0 && offset <= path.length) {{
                                    accountPart = path.slice(0, offset).split('/').filter(Boolean).at(-1);
                                }} else if (offset <= 0) {{
                                    // A path or full URL pattern can include /author/item-type/id.
                                    const segments = path.split('/').filter(Boolean);
                                    if (segments.length >= 3) accountPart = segments[0];
                                }}
                                const linkAuthor = accountPart && decodeURIComponent(accountPart);
                                item.author_matches = Boolean(author && linkAuthor &&
                                    author.replace(/^@/, '').toLowerCase() ===
                                    linkAuthor.replace(/^@/, '').toLowerCase());
                            }}
                        }}
                    }} catch {{
                        // Keep the item text when its link cannot be parsed.
                    }}
                }}
                if (pinnedSelector) {{
                    item.pinned = Boolean(el.querySelector(pinnedSelector));
                }}
                return item;
            }});
        }}
        return {empty_result};
    }}"""


def matches_site(profile, url):
    return bool(profile.get("match") and profile["match"] in url)


def extraction_script(profile, *, all_items=False):
    if profile and profile.get("item_selector") and profile.get("text_selector"):
        return build_extract_js(profile, fallback_on_empty=not all_items)
    return FALLBACK_JS


def extract_data(page):
    profile = next((p for p in load_profiles() if matches_site(p, page.url)), None)
    return page.evaluate(extraction_script(profile))


def wait_for_account(evaluate):
    deadline = time.monotonic() + 10
    while True:
        try:
            actual = evaluate()
        except Exception as exc:
            actual = None
            reason = f"取得不能 ({type(exc).__name__})"
        else:
            reason = repr(actual) if actual is not None else "取得不能 (null)"

        remaining = deadline - time.monotonic()
        if actual is not None:
            return (actual, reason) if remaining >= 0 else (None, "取得不能 (timeout)")
        if remaining <= 0:
            return None, reason
        time.sleep(min(0.5, remaining))
        if time.monotonic() >= deadline:
            return None, reason


def check_account(page, browser_profile, requested_url=None):
    accounts = {a["service"]: a for a in expected_accounts(browser_profile or {})}
    if not accounts:
        return True
    profiles = load_profiles()
    matching = (
        profile
        for url in (page.url, requested_url)
        if url is not None
        for profile in profiles
        if "account_check" in profile and matches_site(profile, url)
        and profile["account_check"]["service"] in accounts
    )
    site = next(matching, None)
    if site is not None:
        expected = accounts[site["account_check"]["service"]]
        try:
            settings = load_plugin_settings(browser_profile, service=expected["service"])
        except SettingsRefused as exc:
            print(f"プラグイン設定の読み込みを拒否しました: {exc}", file=sys.stderr)
            return False
        name = (settings or {}).get("session", {}).get("expired_check")
        js = site.get("session_checks", {}).get(name)
        if name and js is None:
            print("設定の不整合: session_checks に必要な判定がありません", file=sys.stderr)
            return False

        def session_expired():
            if js is None:
                return False
            try:
                expired = page.evaluate(js)
            except Exception:
                return False
            if expired:
                print(f"セッション切れ ({expected['service']})。手動で再ログインしてください。", file=sys.stderr)
            return bool(expired)

        if session_expired():
            return False

        check = site["account_check"]
        actual, reason = wait_for_account(lambda: page.evaluate(check["js"]))
        if actual is not None and actual == expected["account_id"]:
            return True
        if session_expired():
            return False
        print(f"アカウント照合失敗 ({expected['service']}) "
              f"想定={expected['account_id']!r}, 実際={reason}", file=sys.stderr)
        return False
    return True


def all_pages(browser):
    pages = []
    for ctx in browser.contexts:
        pages.extend(ctx.pages)
    return pages


def find_page(browser, url_filter):
    for page in all_pages(browser):
        if url_filter in page.url:
            return page
    return None


def cmd_list(browser):
    pages = all_pages(browser)
    if not pages:
        print("(タブなし)")
        return 0
    for i, page in enumerate(pages):
        try:
            title = page.title()
        except Exception:
            title = ""
        print(f"{i}\t{title}\t{page.url}")
    return 0


def cmd_activate(browser, url_filter):
    page = find_page(browser, url_filter)
    if page is None:
        print(f"一致するタブが見つかりません (filter={url_filter})")
        return 1
    page.bring_to_front()
    print(f"前面化しました: {page.url}")
    return 0


def cmd_open(browser, url, browser_profile=None):
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    page = None
    for p in ctx.pages:
        if p.url in ("about:blank", ""):
            page = p
            break
    if page is None:
        page = ctx.new_page()
    page.goto(url, wait_until="domcontentloaded", timeout=30000)
    if not check_account(page, browser_profile, requested_url=url):
        return 1
    print(f"開きました: {page.title()} | {page.url}")
    return 0


def save_markdown(page, data, summary=None):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_file = OUT_DIR / f"tab_{stamp}.md"
    lines = [
        "# Exported Tab",
        f"- URL: {page.url}",
        f"- Title: {page.title()}",
        f"- Exported At: {datetime.now().isoformat()}",
        "",
    ]
    for item in data:
        lines.append(f"## Item {item['index']}" + (f" ({item['time']})" if item["time"] else ""))
        lines.append("")
        if summary is not None and item.get("url"):
            lines.extend([f"- ID: {item.get('id', '—')} | {item['url']}", ""])
        lines.append(item["text"])
        lines.append("")
    if summary is not None:
        lines.extend(["## サマリ", "", *(f"- {line}" for line in summary), ""])
    out_file.write_text("\n".join(lines), encoding="utf-8")
    print(f"保存完了: {out_file}")
    return 0


def cmd_extract(browser, url_filter, browser_profile=None, *, scroll=False,
                max_scrolls=None, baseline=None, all_items=False, stall=3, max_items=1000):
    page = find_page(browser, url_filter) if url_filter else (all_pages(browser) or [None])[0]
    if page is None:
        print(f"一致するタブが見つかりません (filter={url_filter})")
        return 1
    page.wait_for_load_state("domcontentloaded", timeout=10000)
    if not check_account(page, browser_profile):
        return 1
    if not (scroll or all_items):
        return save_markdown(page, extract_data(page))

    site = next((p for p in load_profiles() if matches_site(p, page.url)), {})
    service = (site.get("account_check") or {}).get("service") or site.get("service")
    key = f"{browser_profile['name']}:{service}" if service and browser_profile else None
    baselines = load_baselines(BASELINE_FILE)
    if baseline is None and key:
        baseline = baselines.get(key)
    require_author = bool(site.get("author_selector"))
    script = extraction_script(site, all_items=all_items)
    if all_items:
        driver = SlideDriver(page, site, script)
        items, duplicates, reason, candidate = collect_all(
            driver, stall=stall, max_scrolls=100 if max_scrolls is None else max_scrolls,
            max_items=max_items, baseline=baseline, require_author=require_author,
        )
        complete = reason == "baseline"
    else:
        items, duplicates, complete, candidate = collect_scroll(
            page, lambda: page.evaluate(script), 10 if max_scrolls is None else max_scrolls,
            baseline, require_author,
        )
    status = "完全到達" if complete else "部分結果"
    if all_items and reason == "end":
        status = "終端到達"
    updated = False
    baseline_error = None
    if complete and candidate and key:
        try:
            updated = advance_baseline(BASELINE_FILE, key, candidate, baseline)
        except (OSError, ValueError, RuntimeError) as exc:
            baseline_error = exc
    candidate_rule = "リンクと抽出した著者 ID の一致が必要" if require_author else "著者条件なし"
    summary = [
        f"取得件数: {len(items)}",
        f"重複除去数: {duplicates}",
        f"到達状況: {status}",
        f"完全到達条件: 非固定・数値 ID が基準 ID 以下、{candidate_rule}",
        f"新しい基準 ID 候補: {candidate or 'なし'}（非固定・数値 ID あり、{candidate_rule}）",
        f"baseline 更新: {'あり' if updated else 'なし'}",
    ]
    if all_items:
        summary.append(f"stop_reason: {reason}")
        if not site:
            summary.append(SLIDE_FALLBACK)
        elif script == FALLBACK_JS:
            summary.append("抽出セレクタ未設定（本文テキストにフォールバック）。精度が落ちる場合があります。")
    if baseline_error is not None:
        summary.append(f"baseline 更新エラー: {baseline_error}")
    result = save_markdown(page, items, summary)
    print("\n".join(summary))
    return 1 if baseline_error is not None else result


def cmd_shot(browser, out_path, url_filter, browser_profile=None, *, full=False,
             max_height=20000, max_shots=40, sticky_top=None):
    page = find_page(browser, url_filter) if url_filter else None
    if page is None:
        pages = all_pages(browser)
        page = pages[-1] if pages else None
    if page is None:
        print("タブがありません")
        return 1
    if not check_account(page, browser_profile):
        return 1
    if not out_path:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = f"shot_{stamp}.png"
    root = OUT_DIR.resolve()
    out_path = (root / out_path).resolve()
    if root not in out_path.parents:
        raise ValueError("shot の保存先は exports 配下を指定してください")
    root.mkdir(parents=True, exist_ok=True)
    if full:
        site = next((p for p in load_profiles() if matches_site(p, page.url)), None)
        driver = SlideDriver(page, site)
        result = capture_full(
            driver, out_path, max_height=max_height, max_shots=max_shots,
            sticky_top=driver.sticky_top if sticky_top is None else sticky_top,
        )
        print(f"保存完了: {out_path} (対象: {page.url})")
        print(f"総高さ: {result.height}px / 撮影枚数: {result.shots} / "
              f"truncated={str(result.truncated).lower()} / stop_reason={result.reason}")
        if site is None:
            print(SLIDE_FALLBACK)
    else:
        page.screenshot(path=out_path)
        print(f"保存完了: {out_path} (対象: {page.url})")
    return 0


def main():
    parser = argparse.ArgumentParser(description="CDP 常駐ブラウザのタブ操作")
    parser.add_argument("--profile", help="ブラウザプロファイル名 (既定: 登録表の先頭)")
    commands = parser.add_subparsers(dest="command", required=True)
    from account_cli import add_account_parser, run_account
    add_account_parser(commands)
    commands.add_parser("list")
    commands.add_parser("open").add_argument("url")
    commands.add_parser("activate").add_argument("filter", nargs="?", default="")
    extract_parser = commands.add_parser("extract")
    extract_parser.add_argument("filter", nargs="?", default="")
    modes = extract_parser.add_mutually_exclusive_group()
    modes.add_argument("--scroll", action="store_true")
    modes.add_argument("--all", dest="all_items", action="store_true")
    extract_parser.add_argument("--stall", type=int)
    extract_parser.add_argument("--max-items", type=int)
    extract_parser.add_argument("--max-scrolls", type=int)
    extract_parser.add_argument("--baseline")
    shot_parser = commands.add_parser("shot")
    shot_parser.add_argument("path", nargs="?", default="")
    shot_parser.add_argument("filter", nargs="?", default="")
    shot_parser.add_argument("--full", action="store_true")
    shot_parser.add_argument("--max-height", type=int)
    shot_parser.add_argument("--max-shots", type=int)
    shot_parser.add_argument("--sticky-top", type=int)
    # ============================================================
    # § 書き込み系コマンド（post / reply / quote / note / igpost）の登録
    # ============================================================
    from post_cli import add_igpost_parser, add_post_parser, add_quote_parser, add_reply_parser, run_post
    from note_cli import add_note_parser, run_note

    add_post_parser(commands)
    add_reply_parser(commands)
    add_quote_parser(commands)
    add_igpost_parser(commands)
    add_note_parser(commands)
    # ============================================================
    # § 状態変更系コマンド（reaction / follow）の登録
    # ============================================================
    from action_cli import add_action_parsers, run_action

    add_action_parsers(commands)
    # ============================================================
    # § 読み取り系コマンド（search）の登録
    # ============================================================
    from search_cli import add_search_parser, run_search

    add_search_parser(commands)
    # ============================================================
    # § 読み取り系コマンド（asearch / adetail）の登録
    # ============================================================
    from amazon_search import add_amazon_parser, run_amazon

    add_amazon_parser(commands)

    # ============================================================
    # § 市場検索と出品下書きの登録
    # ============================================================
    from listing_cli import add_listing_parser, run_listing
    from market_search import add_market_parser, run_market

    add_listing_parser(commands)
    add_market_parser(commands)
    args = parser.parse_args()

    if args.command == "extract":
        if not (args.scroll or args.all_items) and (
                args.max_scrolls is not None or args.baseline is not None):
            extract_parser.error("--max-scrolls と --baseline には --scroll または --all が必要です")
        if not args.all_items and (args.stall is not None or args.max_items is not None):
            extract_parser.error("--stall と --max-items には --all が必要です")
        if any(value is not None and value < 1 for value in (args.stall, args.max_items)):
            extract_parser.error("--stall と --max-items は 1 以上を指定してください")
        if args.max_scrolls is not None and args.max_scrolls < 0:
            extract_parser.error("--max-scrolls は 0 以上を指定してください")
        if args.baseline is not None and not numeric_id(args.baseline):
            extract_parser.error("--baseline は数値 ID を指定してください")

    if args.command in {"asearch", "msearch", "ysearch"} and not 1 <= args.limit <= 48:
        parser.error("--limit は 1〜48 を指定してください")

    if args.command == "search":
        if args.limit < 1:
            parser.error("--limit は 1 以上を指定してください")
        if args.max_scrolls < 0:
            parser.error("--max-scrolls は 0 以上を指定してください")

    if args.command == "shot":
        if not args.full and any(value is not None for value in (
                args.max_height, args.max_shots, args.sticky_top)):
            shot_parser.error("--max-height、--max-shots、--sticky-top には --full が必要です")
        if any(value is not None and value < 1 for value in (args.max_height, args.max_shots)):
            shot_parser.error("--max-height と --max-shots は 1 以上を指定してください")
        if args.sticky_top is not None and args.sticky_top < 0:
            shot_parser.error("--sticky-top は 0 以上を指定してください")

    try:
        profiles = load_browser_profiles()
        profile = (profiles[0] if args.profile is None else
                   next((p for p in profiles if p["name"] == args.profile), None))
        if profile is None:
            parser.error(f"不明なブラウザプロファイル: {args.profile}")
        if args.command == "account":
            return run_account(args, profile, load_profiles, wait_for_account)

        if args.command in {"post", "reply", "quote", "igpost"}:
            return run_post(args, profile, load_profiles, extraction_script, wait_for_account, OUT_DIR)

        if args.command in {"reaction", "follow"}:
            return run_action(args, profile, load_profiles, extraction_script, wait_for_account, OUT_DIR)

        if args.command == "note":
            return run_note(args, profile, load_profiles, wait_for_account, OUT_DIR)

        if args.command == "search":
            return run_search(args, profile, load_profiles, wait_for_account, OUT_DIR)

        if args.command in {"asearch", "adetail"}:
            return run_amazon(args, profile)

        if args.command in {"msearch", "ysearch"}:
            return run_market(args, profile)

        if args.command == "listing":
            return run_listing(args, profile, load_profiles, wait_for_account, OUT_DIR)

        if args.command in {"open", "extract", "shot"}:
            load_profiles()

        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{profile['cdp_port']}")
            if args.command == "list":
                return cmd_list(browser)
            if args.command == "open":
                return cmd_open(browser, args.url, profile)
            if args.command == "activate":
                return cmd_activate(browser, args.filter)
            if args.command == "extract":
                return cmd_extract(browser, args.filter, profile, scroll=args.scroll,
                                   max_scrolls=args.max_scrolls, baseline=args.baseline,
                                   all_items=args.all_items, stall=args.stall or 3,
                                   max_items=args.max_items or 1000)
            return cmd_shot(browser, args.path, args.filter, profile, full=args.full,
                            max_height=args.max_height or 20000, max_shots=args.max_shots or 40,
                            sticky_top=args.sticky_top)
    except (OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
