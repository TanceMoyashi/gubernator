"""Read-only Amazon.co.jp search and product details.

Responsibilities: read one DOM per command, stop on challenges, and
normalize Japanese product data for text or JSON output.
Public surface: add_amazon_parser, run_amazon.
Dependencies: posting_session for a temporary tab in the profile browser.
"""
import json
import re
import sys
from urllib.parse import quote_plus, urlsplit

from posting_session import posting_page


# ============================================================
# § 例外と定数
# ============================================================
BASE = "https://www.amazon.co.jp"
RESULT = 'div[data-component-type="s-search-result"]'


class ChallengeOrErrorPage(RuntimeError):
    pass


# ============================================================
# § 入力の正規化（ASIN・価格・評価パース）
# ============================================================
def extract_asin(value):
    value = value.strip()
    if re.fullmatch(r"[A-Z0-9]{10}", value):
        return value
    url = urlsplit(value)
    host = url.hostname or ""
    if url.scheme not in ("http", "https") or not any(
            host == domain or host.endswith("." + domain)
            for domain in ("amazon.co.jp", "amazon.com")):
        raise ValueError("ASIN または商品 URL が不正です")
    match = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:/|$)", url.path)
    if not match:
        raise ValueError("ASIN または商品 URL が不正です")
    return match[1]


def build_search_url(keyword):
    return BASE + "/s?k=" + quote_plus(keyword)


def parse_count(raw):
    match = re.search(r"\d+(?:,\d{3})*", raw or "")
    return int(match[0].replace(",", "")) if match else None


def parse_price_jpy(raw):
    return parse_count(raw)


def parse_rating(raw):
    match = re.search(r"5つ星のうち\s*(\d+(?:\.\d+)?)|"
                      r"(\d+(?:\.\d+)?)\s+out of 5 stars", raw or "", re.I)
    return float(match[1] or match[2]) if match else None


def _fields(raw, asin, url):
    price = " ".join((raw.get("price_raw") or "").split()) or None
    return {
        "asin": asin, "title": " ".join((raw.get("title") or "").split()),
        "price_jpy": parse_price_jpy(price), "price_display": price,
        "rating": parse_rating(raw.get("rating_raw")),
        "reviews": parse_count(raw.get("reviews_raw")), "url": url,
    }


def shape_search_results(raw_items, limit):
    items = []
    seen = set()
    for raw in raw_items:
        asin = (raw.get("asin") or "").strip()
        if not asin or asin in seen:
            continue
        seen.add(asin)
        item = _fields(raw, asin, raw.get("url") or f"{BASE}/dp/{asin}")
        items.append(dict(item, rank=len(items) + 1, sponsored=bool(raw.get("sponsored"))))
        if len(items) >= limit:
            break
    return items


def shape_detail(raw, asin, url):
    stock = raw.get("availability_raw") or ""
    if "在庫切れ" in stock or "currently unavailable" in stock.lower():
        availability = "在庫切れ"
        raw = dict(raw, price_raw=None)
    elif "在庫あり" in stock or "in stock" in stock.lower():
        availability = "在庫あり"
    else:
        availability = "不明"
    return dict(_fields(raw, asin, url), availability=availability)


# ============================================================
# § 抽出 JS
# ============================================================
SEARCH_JS = """selector => {
    const items = Array.from(document.querySelectorAll(selector), el => {
        const text = s => el.querySelector(s)?.textContent.trim();
        const link = el.querySelector('h2 a') || el.querySelector('a.a-link-normal[href*="/dp/"]');
        return {
            asin: el.dataset.asin,
            title: text('h2') || link?.getAttribute('aria-label'),
            url: link?.href,
            price_raw: text('.a-price .a-offscreen') || text('.a-price-whole'),
            rating_raw: text('.a-icon-alt'),
            reviews_raw: text('a[href*="customerReviews"]') || text('.s-underline-text'),
            sponsored: !!el.querySelector('[data-component-type="s-sponsored-label-info-icon"]')
                || Array.from(el.querySelectorAll('span,small,a,div'))
                    .some(n => n.textContent.trim() === 'スポンサー')
        };
    });
    const no_results = /一致する商品はありません|一致する結果はありません|検索結果はありません|No results for/i
        .test(document.body.innerText);
    return {items, no_results};
}"""

DETAIL_JS = """() => {
    const text = s => document.querySelector(s)?.textContent.trim();
    let price_raw;
    for (const scope of ['#corePrice_feature_div', '#corePriceDisplay_desktop_feature_div',
                         '#buybox', '#apex_desktop']) {
        price_raw = Array.from(document.querySelectorAll(scope + ' .a-offscreen'),
                               el => el.textContent.trim())
            .find(value => /[￥¥]|^\d[\d,]*\s*円/.test(value)) || text(scope + ' .a-price-whole');
        if (price_raw) break;
    }
    return {
        title: text('#productTitle'), price_raw,
        availability_raw: text('#availability'),
        rating_raw: document.querySelector('#acrPopover')?.title
            || text('#acrPopover .a-icon-alt, #averageCustomerReviews .a-icon-alt'),
        reviews_raw: text('#acrCustomerReviewText')
    };
}"""

CHALLENGE_JS = """() => /captcha/i.test(location.pathname)
    || !!document.querySelector('form[action*="validateCaptcha"]')
    || document.title.includes('ロボットではありません')"""


# ============================================================
# § ページ取得とチャレンジ検出
# ============================================================
def _wait_for_results(page):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    try:
        page.wait_for_selector(RESULT, timeout=10000)
    except PlaywrightTimeout:
        return False
    return True


def _read_page(profile, url, search):
    with posting_page(profile) as page:
        response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
        if response and response.status >= 400:
            raise ChallengeOrErrorPage
        found = _wait_for_results(page) if search else False
        if page.evaluate(CHALLENGE_JS):
            raise ChallengeOrErrorPage
        if search:
            raw = page.evaluate(SEARCH_JS, RESULT)
            items = raw["items"]
            if items and not any((item.get("asin") or "").strip() for item in items):
                raise ChallengeOrErrorPage
            if not found or not items:
                if raw["no_results"]:
                    return []
                raise ChallengeOrErrorPage
            return items
        raw = page.evaluate(DETAIL_JS)
        if not raw.get("title"):
            raise ChallengeOrErrorPage
        return raw


# ============================================================
# § コマンド実装
# ============================================================
def _print_item(item):
    prefix = f"{item['rank']}. " if "rank" in item else ""
    if item.get("sponsored"):
        prefix += "[スポンサー] "
    print(f"{prefix}{item['title']} ({item['asin']})")
    print(f"  {item['price_display'] or '価格不明'}  {item.get('availability', '')}"
          f"  評価 {item['rating'] if item['rating'] is not None else '-'}"
          f"  レビュー {item['reviews'] if item['reviews'] is not None else '-'}")
    print(f"  {item['url']}")


def run_amazon(args, profile):
    search = args.command == "asearch"
    if search:
        url = build_search_url(args.query)
    else:
        asin = extract_asin(args.product)
        url = f"{BASE}/dp/{asin}"
    try:
        raw = _read_page(profile, url, search)
    except ChallengeOrErrorPage:
        if args.json:
            print(json.dumps({"error": "challenge_or_error_page", "url": url}))
        else:
            print("challenge_or_error_page: Amazon の確認画面またはエラーページです", file=sys.stderr)
        return 1

    if search:
        items = shape_search_results(raw, args.limit)
        result = {"profile": profile["name"], "query": args.query,
                  "count": len(items), "items": items}
    else:
        result = shape_detail(raw, asin, url)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif search:
        print(f"{args.query}（{len(items)}件）")
        for item in items:
            _print_item(item)
    else:
        _print_item(result)
    return 0


# ============================================================
# § CLI 登録
# ============================================================
def add_amazon_parser(commands):
    search = commands.add_parser("asearch", help="Amazon.co.jp の商品検索")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=10)
    detail = commands.add_parser("adetail", help="Amazon.co.jp の商品詳細")
    detail.add_argument("product", metavar="ASIN|URL")
    for parser in (search, detail):
        parser.add_argument("--json", action="store_true")
