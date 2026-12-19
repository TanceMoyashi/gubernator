"""Read-only Mercari and Yahoo Auctions search.

Responsibilities: collect DOM cards, stop on challenges and normalize results.
Public surface: add_market_parser, run_market.
Dependencies: amazon_search for numeric parsing and posting_session for a tab.
"""
import json
import random
import re
import sys
from urllib.parse import quote_plus

from amazon_search import ChallengeOrErrorPage, parse_count, parse_price_jpy
from posting_session import posting_page


# ============================================================
# § 例外と定数
# ============================================================
MERCARI = "https://jp.mercari.com"
YAHOO = "https://auctions.yahoo.co.jp"
NO_RESULTS = r"""/見つかりません|該当する商品はありません|一致する商品はありません|検索結果はありません|検索結果[：:\s]*0件/.test(document.body?.innerText || '')"""


# ============================================================
# § 入力の正規化（価格・件数パース）
# ============================================================
def build_search_url(service, keyword):
    prefix = {"mercari": MERCARI + "/search?keyword=", "yahoo": YAHOO + "/search/search?p="}
    return prefix[service] + quote_plus(keyword)


def _text(value):
    return " ".join((value or "").split()) or None


# ============================================================
# § メルカリ抽出
# ============================================================
MERCARI_RESULT = 'a[href*="/item/"]'
MERCARI_JS = r"""selector => {
    const items = Array.from(document.querySelectorAll(selector), link => {
        const card = link.closest('li') || link;
        const img = card.querySelector('img');
        const price = Array.from(card.querySelectorAll('*'))
            .find(el => /[¥￥]\s*\d/.test(el.textContent)
                && !Array.from(el.children).some(child => /[¥￥]\s*\d/.test(child.textContent)));
        return {
            href: link.getAttribute('href'),
            title: img?.alt || link.getAttribute('aria-label') || '',
            price_raw: price?.textContent.trim() ??
                (/[¥￥]\s*\d/.test(card.textContent) ? card.textContent.trim() : null),
            sold: card.textContent.includes('SOLD') || !!card.querySelector('[class*="sold" i]'),
            thumbnail: img?.src || null
        };
    });
    return {items, no_results: """ + NO_RESULTS + """};
}"""


# ============================================================
# § ヤフオク抽出
# ============================================================
YAHOO_RESULT = 'a[href*="/auction/"]'
YAHOO_JS = r"""selector => {
    const items = [];
    const seen = new Set();
    for (const link of document.querySelectorAll(selector)) {
        const card = link.closest('li') || link;
        if (seen.has(card)) continue;
        seen.add(card);
        const img = card.querySelector('img');
        const text_link = Array.from(card.querySelectorAll('a[href*="/auction/"]'))
            .find(a => a.textContent.trim());
        items.push({
            href: link.getAttribute('href'),
            title: img?.alt || text_link?.textContent.trim() || '',
            text: card.innerText || '',
            thumbnail: img?.src || null
        });
    }
    return {items, no_results: """ + NO_RESULTS + """};
}"""


# ============================================================
# § ページ取得とチャレンジ検出
# ============================================================
CHALLENGE_JS = """() => /captcha/i.test(location.pathname)
    || !!document.querySelector('form[action*="captcha" i]')"""
CHALLENGE_TEXT_JS = """() =>
    /ロボットではありません|私はロボットではありません|アクセスが集中しています|本人確認のお願い|不正なアクセス/
        .test(document.body?.innerText || '')"""


def _read_page(profile, service, url, limit):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    mercari = service == "mercari"
    selector, script = (MERCARI_RESULT, MERCARI_JS) if mercari else (YAHOO_RESULT, YAHOO_JS)
    shape = shape_mercari_results if mercari else shape_yahoo_results
    with posting_page(profile) as page:
        response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
        if response and response.status >= 400:
            raise ChallengeOrErrorPage
        try:
            page.wait_for_selector(selector, timeout=15000)
        except PlaywrightTimeout:
            pass  # A zero-result page has no cards.
        cards = []
        previous = 0
        for attempt in range(4):
            if page.evaluate(CHALLENGE_JS):
                raise ChallengeOrErrorPage
            raw = page.evaluate(script, selector)
            if not raw["items"] and not raw["no_results"] and page.evaluate(CHALLENGE_TEXT_JS):
                raise ChallengeOrErrorPage
            cards.extend(raw["items"])
            items = shape(cards, limit)
            if not items and not raw["no_results"]:
                raise ChallengeOrErrorPage
            if not mercari or len(items) >= limit or len(items) == previous or attempt == 3:
                return items
            previous = len(items)
            page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(random.uniform(1200, 2800))


# ============================================================
# § 整形
# ============================================================
def _shape(raw_items, limit, mercari):
    pattern = r"/item/(m\d+)" if mercari else r"/auction/([a-zA-Z0-9]+)"
    prefix = MERCARI + "/item/" if mercari else YAHOO + "/auction/"
    items = []
    seen = set()
    for raw in raw_items:
        if len(items) >= limit:
            break
        match = re.search(pattern, raw.get("href") or "")
        if not match or match[1] in seen:
            continue
        seen.add(match[1])
        price = _text(raw.get("price_raw"))
        # A price block can include other numbers before the current price.
        amount = re.search(r"[¥￥]\s*[\d,]+|\d[\d,]*\s*円", price or "")
        title = _text(raw.get("title")) or ""
        if mercari and title.endswith("のサムネイル"):
            title = title[: -len("のサムネイル")].strip()
        item = {"rank": len(items) + 1, "id": match[1], "title": title,
                "price_display": price, "price_jpy": parse_price_jpy(amount[0] if amount else price),
                "url": prefix + match[1], "thumbnail": raw.get("thumbnail")}
        if mercari:
            item["sold"] = bool(raw.get("sold"))
        else:
            item.update(bids=parse_count(raw.get("bids_raw")), seller=_text(raw.get("seller")),
                        time_left=_text(raw.get("time_raw")))
        items.append(item)
    return items


def shape_mercari_results(raw_items, limit):
    return _shape(raw_items, limit, True)


def _yahoo_price(lines):
    for index, line in enumerate(lines):
        if line == "現在" and index + 1 < len(lines):
            match = re.search(r"[\d,]+\s*円", lines[index + 1])
            if match:
                return match[0], index + 1
    for index, line in enumerate(lines):
        if re.fullmatch(r"[\d,]+\s*円", line):
            return line, index
    return None, -1


def shape_yahoo_results(raw_items, limit):
    items = []
    seen = set()
    for raw in raw_items:
        if len(items) >= limit:
            break
        match = re.search(r"/auction/([a-zA-Z0-9]+)", raw.get("href") or "")
        if not match or match[1] in seen:
            continue
        seen.add(match[1])
        lines = [line.strip() for line in (raw.get("text") or "").splitlines()
                 if line.strip()]
        price, price_index = _yahoo_price(lines)
        bids = None
        time_left = None
        for index in range(price_index + 1, len(lines)):
            if re.fullmatch(r"\d+", lines[index]):
                bids = int(lines[index])
                if index + 1 < len(lines):
                    time_left = lines[index + 1]
                break
        items.append({
            "rank": len(items) + 1, "id": match[1],
            "title": _text(raw.get("title")) or "",
            "price_display": price, "price_jpy": parse_price_jpy(price),
            "url": YAHOO + "/auction/" + match[1],
            "thumbnail": raw.get("thumbnail"),
            "bids": bids, "seller": None, "time_left": time_left,
        })
    return items


# ============================================================
# § コマンド実装
# ============================================================
def run_market(args, profile):
    from playwright.sync_api import Error as PlaywrightError
    service = "mercari" if args.command == "msearch" else "yahoo"
    url = build_search_url(service, args.query)
    try:
        items = _read_page(profile, service, url, args.limit)
    except ChallengeOrErrorPage:
        if args.json:
            print(json.dumps({"error": "challenge_or_error_page", "url": url}))
        else:
            print(f"challenge_or_error_page: {service} の確認画面またはエラーページです",
                  file=sys.stderr)
        return 1
    except PlaywrightError as exc:
        raise RuntimeError(str(exc)) from exc
    if args.json:
        print(json.dumps({"profile": profile["name"], "service": service, "query": args.query,
                          "count": len(items), "items": items}, ensure_ascii=False, indent=2))
    else:
        print(f"{args.query}（{len(items)}件）")
        for item in items:
            print(f"{item['rank']}. {item['title']} ({item['id']})")
            detail = "SOLD" if item.get("sold") else ""
            if service == "yahoo":
                bids = item["bids"] if item["bids"] is not None else "-"
                detail = f"入札 {bids}  {item['time_left'] or '-'}  {item['seller'] or '-'}"
            print(f"  {item['price_display'] or '価格不明'}  {detail}")
            print(f"  {item['url']}")
    return 0


# ============================================================
# § CLI 登録
# ============================================================
def add_market_parser(commands):
    for command, label in (("msearch", "メルカリ"), ("ysearch", "ヤフオク")):
        parser = commands.add_parser(command, help=label + "の商品検索")
        parser.add_argument("query")
        parser.add_argument("--limit", type=int, default=10)
        parser.add_argument("--json", action="store_true")
