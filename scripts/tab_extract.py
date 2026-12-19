#!/usr/bin/env python3
"""開いているタブ（CDP 接続中のブラウザ）から内容を抽出し Markdown 保存する。

使い方: tab_extract.py [URLフィルタ文字列]
手動トリガー専用。自動巡回には使わないこと。
抽出ロジックは tabctl.py と共通（ローカル設定のプロファイル→全体テキスト）。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from playwright.sync_api import sync_playwright

from browser_profiles import load_browser_profiles
from tabctl import CDP_URL, check_account, find_page, save_markdown, extract_data, load_profiles


def main():
    url_filter = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        profiles = load_browser_profiles()
        main_profile = next((profile for profile in profiles if profile["name"] == "main"), None)
        if main_profile is None:
            raise ValueError("main ブラウザプロファイルが登録されていません")
        load_profiles()
        return extract_main_tab(url_filter, main_profile)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def extract_main_tab(url_filter, main_profile):
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(CDP_URL)
        page = find_page(browser, url_filter) if url_filter else None
        if page is None:
            print(f"一致するタブが見つかりません (filter={url_filter})")
            return 1
        page.wait_for_load_state("domcontentloaded", timeout=10000)
        if not check_account(page, main_profile):
            return 1
        return save_markdown(page, extract_data(page))


if __name__ == "__main__":
    sys.exit(main())
