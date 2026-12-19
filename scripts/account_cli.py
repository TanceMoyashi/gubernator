"""Read-only account checks on existing tabs."""
import json

from browser_profiles import expected_accounts


# § CLI -----------------------------------------------------------------------
def add_account_parser(commands):
    commands.add_parser("account", help="開いているタブでアカウントを照合")


# § Account checks ------------------------------------------------------------
def run_account(args, profile, load_profiles, wait_for_account):
    expected = {a["service"]: a["account_id"] for a in expected_accounts(profile)}
    checks = {}
    for site in load_profiles():
        check = site.get("account_check")
        if check and check["service"] in expected and site.get("match"):
            checks.setdefault(check["service"], []).append((site["match"], check["js"]))

    rows = []
    if checks:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as client:
            browser = client.chromium.connect_over_cdp(f"http://127.0.0.1:{profile['cdp_port']}")
            pages = [page for ctx in browser.contexts for page in ctx.pages]
            for service, definitions in checks.items():
                found = next(((page, js) for pattern, js in definitions
                              for page in pages if pattern in page.url), None)
                actual = match = None
                if found:
                    page, js = found
                    actual, _ = wait_for_account(lambda: page.evaluate(js))
                    match = actual == expected[service]
                rows.append(dict(service=service, expected=expected[service],
                                 actual=actual, match=match))
    print(json.dumps(rows, ensure_ascii=False))
    return 0
