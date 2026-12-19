"""Read-only site search: CLI, soft account check, scroll collection.

Responsibilities: the tabctl `search` subcommand. It runs a keyword
search on a site the browser profile is already logged into, collects
results by scrolling, and prints them as structured JSON. Reading is
DOM-based only (no screenshots, no OCR), and search is fully separate
from the write path: no ledger, no rate quota, no plugin RPC.
Site-specific knowledge (the search URL shape, metric selectors) lives
in the site definition's `search` section, never in this module.
Public surface: add_search_parser, run_search. build_search_url,
build_search_js, parse_count, collect_search, soft_account_check and
shape_item are module-level so tests can exercise them directly.
Dependencies: scroll_extract (dedupe keys), posting_session (page setup).
"""
import json
import random
import re
import sys
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from urllib.parse import quote

from browser_profiles import expected_account_for
from posting_session import posting_page
from scroll_extract import item_key

__all__ = [
    "add_search_parser", "run_search", "build_search_url", "build_search_js",
    "parse_count", "collect_search", "soft_account_check", "resolve_search_site",
    "shape_item", "site_service", "validate_search_site", "metric_selectors",
    "metric_patterns",
]


# ============================================================
# § CLI パーサ
# ============================================================
def add_search_parser(commands):
    parser = commands.add_parser(
        "search", help="search a logged-in site and print results as JSON (read-only)")
    parser.add_argument("--service")
    parser.add_argument("query", help="search query (operators such as from: pass through)")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--live", action="store_true",
                        help="use the site's live/latest tab when the definition supports it")
    parser.add_argument("--max-scrolls", type=int, default=10)


# ============================================================
# § 検索 URL の組み立て
# ============================================================
def build_search_url(site, query, live=False):
    search = site["search"]
    url = search["url_template"].replace("{q}", quote(query, safe=""))
    if live and search.get("live_param"):
        url += search["live_param"]
    return url


def site_service(site):
    return (site.get("account_check") or {}).get("service") or site.get("service")


def site_label(site):
    return site.get("match") or site_service(site) or "?"


def resolve_search_site(sites, browser_profile, service=None):
    if service is not None and not expected_account_for(browser_profile or {}, service):
        raise ValueError(f"No expected account for {service}")
    for site in sites:
        if "search" in site and not isinstance(site["search"], dict):
            raise ValueError(
                f"サイト定義 ({site_label(site)}) の search 節が辞書ではありません")
    candidates = [site for site in sites if isinstance(site.get("search"), dict)]
    if not candidates and service is None:
        return None
    expected = (browser_profile or {}).get("expected_account") or {}
    if service is None:
        service = expected.get("service")
    if service:
        matches = [site for site in candidates if site_service(site) == service]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise ValueError(
                f"想定アカウントのサービス ({service}) に対応する検索定義がありません")
        raise ValueError(
            f"サービス ({service}) に対応する検索定義が複数あります。対象を1つに絞ってください")
    if len(candidates) == 1:
        return candidates[0]
    raise ValueError(
        "検索定義が複数あり、想定アカウントでも判別できません。対象を1つに絞ってください")


# ============================================================
# § サイト定義の検証（検索時にだけ行い、他のコマンドへ波及させない）
# ============================================================
RESERVED_METRIC_NAMES = {"id", "author", "author_name", "text", "time", "url",
                         "metrics", "index"}


def validate_search_site(site):
    where = f"サイト定義 (service={site_service(site)!r})"
    if not isinstance(site.get("item_selector"), str) or not site["item_selector"].strip():
        raise ValueError(f"{where}: item_selector が必要です")
    search = site.get("search") or {}
    template = search.get("url_template")
    if not isinstance(template, str) or "{q}" not in template:
        raise ValueError(f"{where}: search.url_template には {{q}} が必要です")
    if "live_param" in search and not isinstance(search["live_param"], str):
        raise ValueError(f"{where}: search.live_param は文字列で指定してください")
    for key in ("item_selector", "text_selector"):
        if key in search and (not isinstance(search[key], str) or not search[key].strip()):
            raise ValueError(f"{where}: search.{key} は空でない文字列で指定してください")
    metrics = search.get("metrics", {})
    if not isinstance(metrics, dict):
        raise ValueError(f"{where}: search.metrics は名前→セレクタの対応表で指定してください")
    for name, spec in metrics.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{where}: search.metrics の指標名が空です")
        if name in RESERVED_METRIC_NAMES:
            raise ValueError(f"{where}: search.metrics の指標名 {name!r} は予約済みです")
        if isinstance(spec, str):
            selector, pattern = spec, None
        elif isinstance(spec, dict):
            selector, pattern = spec.get("selector"), spec.get("label_pattern")
        else:
            raise ValueError(
                f"{where}: search.metrics[{name!r}] はセレクタ文字列か辞書で指定してください")
        if not isinstance(selector, str) or not selector.strip():
            raise ValueError(f"{where}: search.metrics[{name!r}] のセレクタが空です")
        if pattern is not None:
            if not isinstance(pattern, str) or not pattern.strip():
                raise ValueError(
                    f"{where}: search.metrics[{name!r}].label_pattern は文字列で指定してください")
            try:
                compiled = re.compile(pattern)
            except re.error as exc:
                raise ValueError(
                    f"{where}: search.metrics[{name!r}].label_pattern が不正です: {exc}")
            if compiled.groups < 1:
                raise ValueError(
                    f"{where}: search.metrics[{name!r}].label_pattern には"
                    "件数を捕捉するキャプチャ群が必要です")


def metric_selectors(site):
    selectors = {}
    for name, spec in ((site.get("search") or {}).get("metrics") or {}).items():
        selectors[name] = spec["selector"] if isinstance(spec, dict) else spec
    return selectors


def metric_patterns(site):
    patterns = {}
    for name, spec in ((site.get("search") or {}).get("metrics") or {}).items():
        if isinstance(spec, dict) and spec.get("label_pattern"):
            patterns[name] = spec["label_pattern"]
    return patterns


# ============================================================
# § 抽出スクリプトの生成（DOM のみ、視覚解釈は使わない）
# ============================================================
def id_value_regex_js(profile):
    source = profile.get("id_value_pattern")
    default = "/^[0-9]+$/"
    if not isinstance(source, str) or not source:
        return default
    return (f"(() => {{ try {{ return new RegExp({json.dumps(source)}) }} "
            f"catch {{ return {default} }} }})()")


def search_item_selector(profile):
    """Item selector for search result pages (search-section override wins)."""
    return (profile.get("search") or {}).get("item_selector") or profile["item_selector"]


def search_text_selector(profile):
    """Text selector for search result items (search-section override wins)."""
    return (profile.get("search") or {}).get("text_selector") or profile.get("text_selector")


def build_search_js(profile):
    item_sel = json.dumps(search_item_selector(profile))
    text_sel = json.dumps(search_text_selector(profile))
    time_sel = json.dumps(profile.get("time_selector", "time"))
    link_sel = json.dumps(profile.get("id_link_selector"))
    id_pattern = json.dumps(profile.get("id_pattern"))
    author_sel = json.dumps(profile.get("author_selector"))
    metrics = json.dumps(metric_selectors(profile))
    return f"""() => {{
        const itemSelector = {item_sel};
        const linkSelector = {link_sel};
        let pattern;
        try {{
            pattern = {id_pattern} ? new RegExp({id_pattern}) : null;
        }} catch {{
            pattern = null;
        }}
        const authorSelector = {author_sel};
        const textSelector = {text_sel};
        const metricSelectors = {metrics};
        // Parse a status link into {{ id, author, url }}. The author is the
        // path segment right before the ID pattern match (the same rule as
        // build_extract_js), so /users/<author>/posts/<id> yields the
        // author, not "users".
        function parseLink(a) {{
            if (!a?.href) return null;
            try {{
                const url = new URL(a.href);
                const pathMatch = pattern?.exec(url.pathname);
                const match = pathMatch ?? pattern?.exec(url.href);
                if (!{id_value_regex_js(profile)}.test(match?.[1] ?? '')) return null;
                let offset = match.index;
                if (!pathMatch) {{
                    const pathStart = url.href.indexOf(url.pathname, url.origin.length);
                    offset = match.index - pathStart;
                }}
                let author;
                if (offset > 0 && offset <= url.pathname.length) {{
                    author = url.pathname.slice(0, offset).split('/').filter(Boolean).at(-1);
                }} else if (offset <= 0) {{
                    const segments = url.pathname.split('/').filter(Boolean);
                    if (segments.length >= 3) author = segments[0];
                }}
                return {{ id: match[1],
                          author: author ? decodeURIComponent(author) : undefined,
                          url: a.href }};
            }} catch {{
                return null;
            }}
        }}
        const items = Array.from(document.querySelectorAll(itemSelector));
        return items.map((el, idx) => {{
            const item = {{ index: idx + 1, time: '' }};
            // The author's handle comes from the author element's own link
            // when it has one; it decides which status link is the item's
            // own (an article may also link to quoted / referenced posts).
            const nameEl = authorSelector ? el.querySelector(authorSelector) : null;
            let authorHandle;
            if (nameEl) {{
                item.author_name = nameEl.innerText.trim();
                const anchor = nameEl.tagName === 'A' ? nameEl : nameEl.querySelector('a');
                if (anchor?.href) {{
                    try {{
                        const segments = new URL(anchor.href).pathname.split('/').filter(Boolean);
                        if (segments.length) authorHandle = decodeURIComponent(segments.at(-1));
                    }} catch {{
                        // No handle; the candidates below must then agree
                        // on a single author to be attributable at all.
                    }}
                }}
            }}
            const candidates = (linkSelector
                ? Array.from(el.querySelectorAll(linkSelector)) : [])
                .map(parseLink).filter(Boolean);
            let chosen = null;
            if (candidates.length) {{
                if (authorHandle) {{
                    chosen = candidates.find(c => c.author === authorHandle) || null;
                }} else if (new Set(candidates.map(c => c.author)).size <= 1) {{
                    chosen = candidates[0];
                }}
                // Otherwise the item's own post cannot be identified; do
                // not attribute another post's ID / URL / author to it.
            }}
            if (chosen) {{
                item.id = chosen.id;
                item.url = chosen.url;
            }}
            if (authorHandle) {{
                item.author = authorHandle;
            }} else if (chosen?.author) {{
                item.author = chosen.author;
            }}
            // Ownership scoping, applied to text, timestamp and metrics
            // alike: skip nodes inside a nested item, and nodes whose
            // nearest status-link container points at a different post
            // (quoted posts).
            function insideNestedItem(node) {{
                let cur = node;
                while (cur && cur !== el) {{
                    if (cur.matches?.(itemSelector)) return true;
                    cur = cur.parentElement;
                }}
                return false;
            }}
            function belongsToItem(node) {{
                if (!chosen || !linkSelector) return true;
                let cur = node;
                while (cur && cur !== el) {{
                    if (cur.querySelectorAll) {{
                        const links = Array.from(cur.querySelectorAll(linkSelector));
                        if (links.length) {{
                            const first = parseLink(links[0]);
                            return !first || first.id === chosen.id;
                        }}
                    }}
                    cur = cur.parentElement;
                }}
                return true;
            }}
            function firstOwn(selector) {{
                if (!selector) return null;
                for (const node of el.querySelectorAll(selector)) {{
                    if (!insideNestedItem(node) && belongsToItem(node)) return node;
                }}
                return null;
            }}
            const timeEl = firstOwn({time_sel});
            if (timeEl) {{
                item.time = timeEl.getAttribute('datetime') || '';
            }}
            const texts = Array.from(textSelector ? el.querySelectorAll(textSelector) : [])
                .filter(n => !insideNestedItem(n) && belongsToItem(n))
                .map(n => n.innerText.trim())
                .filter(Boolean);
            item.text = texts.join('\\n');
            const raw = {{}};
            for (const [name, selector] of Object.entries(metricSelectors)) {{
                const node = firstOwn(selector);
                raw[name] = node ? {{ text: (node.innerText || '').trim(),
                                      label: node.getAttribute('aria-label') || '' }} : null;
            }}
            item.metrics = raw;
            return item;
        }});
    }}"""


# ============================================================
# § 件数のパース（指標の生値を整数へ、取れないものは None）
# ============================================================
_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
_COUNT_RE = re.compile(rf"^({_NUMBER})\s*([KkMm万]?)$")
# Label scan (fallback when the site definition has no label_pattern for
# the metric): candidates must not be glued to more number-ish or word
# characters on either side (so "1,,2", "-3" and "1e3" yield nothing, and
# dates such as "2024/01/02" or "2024年" yield nothing). A suffix counts
# only when it is not the head of a word ("3 mentions" is 3, not 3M).
# The scan returns a value only when exactly one candidate survives:
# with several numbers the metric cannot be identified ("56 Likes
# 2 Replies" is ambiguous), while "2024年 56 Likes" leaves only 56.
_COUNT_SEARCH_RE = re.compile(
    rf"(?<![0-9,./A-Za-z-])({_NUMBER})\s*([KkMm万](?![A-Za-z]))?(?![0-9年月日,./A-Za-z-])")
_MULTIPLIERS = {"": 1, "k": 1000, "m": 1000000, "万": 10000}
_MAX_DIGITS = 15


def _parse_number(raw):
    if raw is None:
        return None
    match = _COUNT_RE.match(str(raw).strip())
    if match is None:
        return None
    digits = match.group(1).replace(",", "").replace(".", "")
    if len(digits) > _MAX_DIGITS:
        return None
    suffix = match.group(2).lower()
    if not suffix and "." in match.group(1):
        return None  # A bare fraction is not a count display.
    try:
        value = Decimal(match.group(1).replace(",", "")) * _MULTIPLIERS[suffix]
    except InvalidOperation:
        return None
    return int(value.to_integral_value(rounding=ROUND_HALF_UP))


def parse_count(text, label=None, label_pattern=None):
    value = _parse_number(text)
    if value is not None:
        return value
    if not label:
        return None
    if label_pattern:
        # The site definition pins this metric's label format: the first
        # capture group is the count. No match means the count is not in
        # the label; never fall back to guessing from other numbers. A
        # capture glued to a sign or a larger number is a fragment of
        # something else ("-3 Likes"), not this metric's count.
        match = re.search(label_pattern, label)
        if match is None or match.lastindex is None or match.lastindex < 1:
            return None
        if match.start(1) > 0 and label[match.start(1) - 1] in "-+0123456789,.eE":
            return None
        return _parse_number(match.group(1))
    values = []
    for match in _COUNT_SEARCH_RE.findall(label):
        value = _parse_number("".join(match))
        if value is not None:
            values.append(value)
    return values[0] if len(values) == 1 else None


def shape_item(item, metric_names, label_patterns=None):
    shaped = {
        "id": item.get("id"),
        "author": item.get("author"),
        "author_name": item.get("author_name"),
        "text": item.get("text", ""),
        "time": item.get("time", ""),
        "url": item.get("url"),
    }
    raw = item.get("metrics") or {}
    patterns = label_patterns or {}
    for name in metric_names:
        entry = raw.get(name)
        shaped[name] = (parse_count(entry.get("text"), entry.get("label"),
                                    label_pattern=patterns.get(name))
                        if entry else None)
    return shaped


# ============================================================
# § アカウントのソフト照合（読み取り用：不一致でも止めない）
# ============================================================
def soft_account_check(page, browser_profile, site, account_wait):
    result = {"expected": None, "actual": None, "match": None}
    expected = (browser_profile or {}).get("expected_account")
    check = (site or {}).get("account_check") or {}
    if check.get("service"):
        expected = expected_account_for(browser_profile or {}, check["service"]) or expected
    if not expected:
        return result
    result["expected"] = expected.get("account_id")
    if check.get("service") != expected.get("service") or not check.get("js"):
        return result
    actual, _reason = account_wait(lambda: page.evaluate(check["js"]))
    result["actual"] = actual
    if actual is not None:
        result["match"] = actual == expected.get("account_id")
    return result


# ============================================================
# § スクロール収集（collect_scroll と同じ作法、停止理由を返す）
# ============================================================
def collect_search(page, extract, *, limit, max_scrolls):
    """Collect up to `limit` unique items by scrolling.

    duplicates counts only repeats of items that were actually adopted:
    once the limit is reached, repeats of never-adopted items are not
    counted (pinned by tests/test_search.py).
    """
    items, seen = [], set()
    duplicates = 0
    reason = "max_scrolls"
    for scrolls in range(max_scrolls + 1):
        new_items = 0
        for item in extract():
            key = item_key(item)
            if key in seen:
                duplicates += 1
            elif len(items) < limit:
                seen.add(key)
                items.append(item)
                new_items += 1
        if len(items) >= limit:
            reason = "limit"
            break
        if not new_items:
            reason = "no_new_items"
            break
        if scrolls == max_scrolls:
            break
        width, height = page.evaluate("() => [window.innerWidth, window.innerHeight]")
        page.mouse.move(width / 2, height / 2)
        page.mouse.wheel(0, round(height * 0.8))
        page.wait_for_timeout(random.uniform(1200, 2800))
    return items, duplicates, reason


# ============================================================
# § 実行の統括
# ============================================================
def run_search(args, profile, load_sites, account_wait, exports_dir):
    site = resolve_search_site(load_sites(), profile, getattr(args, "service", None))
    if site is None:
        raise ValueError("検索定義（search 節）のあるサイトがありません")
    validate_search_site(site)
    live_applied = bool(args.live and site["search"].get("live_param"))
    if args.live and not live_applied:
        print("警告: このサイト定義には live_param が無いため、通常タブで検索します",
              file=sys.stderr)
    url = build_search_url(site, args.query, live=args.live)
    metric_names = list((site["search"].get("metrics") or {}).keys())
    script = build_search_js(site)
    with posting_page(profile) as page:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        try:
            page.wait_for_selector(search_item_selector(site), timeout=15000)
        except Exception:
            pass  # Zero hits is a valid result; collection below returns empty.
        account = soft_account_check(page, profile, site, account_wait)
        if account["match"] is False:
            print(f"警告: 想定外のアカウントで検索しています "
                  f"(想定={account['expected']!r}, 実際={account['actual']!r})",
                  file=sys.stderr)
        elif account["expected"] and account["match"] is None:
            print("注記: アカウントを確認できないまま検索します", file=sys.stderr)
        items, duplicates, reason = collect_search(
            page, lambda: page.evaluate(script),
            limit=args.limit, max_scrolls=args.max_scrolls)
    exports_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    counter = 0
    while True:
        name = (f"search_{stamp}.json" if counter == 0
                else f"search_{stamp}_{counter}.json")
        out_file = exports_dir / name
        try:
            out_file.open("x", encoding="utf-8").close()
            break
        except FileExistsError:
            counter += 1
    result = {
        "profile": profile["name"],
        "service": site_service(site),
        "query": args.query,
        "tab": "live" if live_applied else "top",
        "url": url,
        "account": account,
        "count": len(items),
        "duplicates": duplicates,
        "stop_reason": reason,
        "items": [shape_item(item, metric_names, metric_patterns(site))
                  for item in items],
        "export_file": str(out_file),
    }
    text = json.dumps(result, ensure_ascii=False, indent=2)
    out_file.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0
