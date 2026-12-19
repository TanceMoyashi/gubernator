# gubernator

An always-on browser foundation driven over the Chrome DevTools Protocol
(CDP). A headful Chromium runs in a Docker container on a virtual display;
a CLI (`tabctl`) opens tabs, extracts structured content from the rendered
DOM, takes screenshots (including stitched full-page shots), and performs
closely-guarded posting through site plugins.

The name is Latin for "the one who steers the rudder" — the helmsman.

> 日本語版は後半にあります。

## Why

Browser work by humans and AI agents is dominated by observe → decide →
act round trips. gubernator replaces the repetitive, well-understood part
of that work with plain script execution: extraction reads the DOM
directly (no screenshots/OCR on the reading path), scroll-driven
collection gathers whole feeds with explicit stop reasons, and posting is
only possible through core-side gates — a persistent ledger, rate limits,
and fail-closed account verification.

Specification and guides: [docs/CORE-SPEC.md](docs/CORE-SPEC.md)
(the core's contracts), [docs/MANUAL.md](docs/MANUAL.md) (setup and
daily use), [docs/PLUGIN-SPEC.md](docs/PLUGIN-SPEC.md) (the plugin
contract). Measured comparison against direct AI operation:
[docs/TOKEN-COMPARISON.md](docs/TOKEN-COMPARISON.md). Third-party
notices: [NOTICE](NOTICE).

## Features

- **Multiple browser profiles** with a validated registry
  (`config/profiles.json`); each profile gets its own browser process and
  CDP port, and its persistent profile directory on the host.
- **Tab control**: list / open / activate tabs in the resident browser.
- **Extraction**: structured items (text, timestamp, author, item ID)
  from the current view, one scroll batch (`--scroll`), or the whole feed
  (`--all`) with stop conditions (stall / baseline ID / end / caps) that
  are always reported.
- **Screenshots**: viewport shots, and `--full` stitched full-page shots
  aligned by measured scroll positions, with sticky-header handling and
  explicit truncation reporting.
- **Guarded posting**: drafts in a persistent ledger
  (planned → unknown → confirmed / needs_human), per-profile rate limits
  (hour/day windows, defaults in `config/rate_limits.json`), dry-run,
  reconciliation against the live page, a global halt switch, and account
  verification that fails closed. Sending always goes through the core;
  site plugins run as separate processes over a JSON-RPC channel and can
  only ask the core to act. Replies (`reply`), quote posts (`quote`),
  photo posts (`igpost`), note drafts (`note`), and marketplace listing
  drafts (`listing`) are separate operation types on the same frame, each
  with its own rate limits; `reaction` and `follow` are desired-state
  operations that check the current state first and do nothing when it
  already matches (see below).
- **Read-only searches**: site keyword search (`search`), a product
  search and detail lookup (`asearch` / `adetail`), and marketplace
  searches (`msearch` / `ysearch`). All return structured JSON, read the
  DOM only, and never touch the posting ledger or the rate limits.
- **Safe defaults**: CDP and the VNC emergency port are published on host
  loopback only.

## Requirements

- Docker with the Compose plugin, on a Linux host
- Enough disk for the Chromium profile(s) you keep

## Setup

```sh
git clone <this repository> gubernator
cd gubernator

# Runtime directories (host-side persistent state; never committed)
mkdir -p profile profiles state exports post_media

# Configuration
cp config/profiles.example.json config/profiles.json
# Edit config/profiles.json: set your profile names, and for profiles
# that will post, the expected account (service + account_id) that the
# core will verify before sending.

# Host-side CLI wrapper
cp host/tabctl ~/bin/tabctl   # or anywhere on your PATH
chmod +x ~/bin/tabctl

docker compose up -d --build
```

The first login for each profile is a human task: open the VNC emergency
port (host `127.0.0.1:5900`) through an SSH tunnel, log in once, and the
session persists in the profile directory.

## CLI usage

```sh
tabctl [--profile NAME] list
tabctl [--profile NAME] open <url>
tabctl [--profile NAME] activate [filter]
tabctl [--profile NAME] extract [filter] [--scroll | --all]
       [--baseline ID] [--max-scrolls N] [--stall N] [--max-items N]
tabctl [--profile NAME] shot [path] [filter] [--full]
       [--max-height PX] [--max-shots N] [--sticky-top PX]
tabctl post draft --text "..." [--media file1,file2]
tabctl post send <id> [--dry-run]
tabctl post status [--id ID]
tabctl post reconcile
tabctl post halt [--reason "..."] / tabctl post resume
tabctl post limits
tabctl reply draft --target <status URL | status ID> [--author ID] --text "..." [--media file1,file2]
tabctl reply send <id> [--dry-run]
tabctl reply status [--id ID]
tabctl reply reconcile
tabctl reply halt [--reason "..."] / tabctl reply resume
tabctl reply limits
tabctl quote draft --target <status URL> --author <handle> --text "..."
tabctl quote send <id> [--dry-run] / quote status / quote reconcile / quote limits
tabctl reaction draft --target <status URL> --author <handle> --state liked|unliked
tabctl reaction send <id> [--dry-run] / reaction status / reaction reconcile / reaction limits
tabctl follow draft --target <handle | URL> --state following|not_following
tabctl follow send <id> [--dry-run] / follow status / follow reconcile / follow limits
tabctl igpost draft --text "..." --media file1[,file2]
tabctl igpost send <id> [--dry-run] / igpost status / igpost reconcile / igpost limits
tabctl listing draft --title "..." --description "..." --price N [--media file1,file2]
tabctl listing send <id> --dry-run / listing status / listing limits

tabctl note draft --title "..." --body-file article.md
tabctl note send <id> [--dry-run]
tabctl note status [--id ID]
tabctl note reconcile
tabctl note halt [--reason "..."] / tabctl note resume
tabctl note limits
tabctl [--profile NAME] search "<query>" [--limit N] [--live] [--max-scrolls N]
tabctl [--profile NAME] asearch "<query>" [--limit N] [--json]
tabctl [--profile NAME] adetail <ASIN | URL> [--json]
tabctl [--profile NAME] msearch "<query>" [--limit N] [--json]
tabctl [--profile NAME] ysearch "<query>" [--limit N] [--json]
```

Extraction and screenshots are written under `exports/` on the host.

### Search

`search` is read-only: it runs a keyword query on a site the browser
profile is already logged into, scrolls through the results, and prints
them as structured JSON (post ID, author, text, timestamp, URL, and
like / repost / reply counts where the page exposes them). The same
JSON is saved under `exports/`. Search never touches the posting
ledger or the rate limits.

- The site definition carries the site-specific knowledge in its
  `search` section: a `url_template` with a `{q}` placeholder (query
  operators such as `from:` pass through as part of the query), an
  optional `live_param` appended by `--live`, and a `metrics` map from
  count names to selectors. Counts are read from the DOM (element text
  or `aria-label`) and parsed into integers; a count the page does not
  expose stays `null`.
- Account handling is deliberately weaker than for writes: if the
  browser turns out to be logged in as a different account than the
  profile expects, the search still runs and the result JSON records
  the mismatch (`account.match: false`) with a warning on stderr.

### Product and marketplace searches

`asearch` / `adetail` and `msearch` / `ysearch` are read-only searches
for a product catalog site and two marketplace sites. They follow the
same shape as `search`: a throwaway tab, DOM extraction that collects
raw strings only, and parsing/normalisation in Python (prices, ratings,
bid counts, remaining time). Results are structured JSON (title, price,
ID/ASIN, URL, sold flag or bid state). One search reads one results
page; there is no pagination walking, and a challenge or error page
stops the run instead of being bypassed.

## Marketplace listing drafts

`listing` prepares a marketplace listing on the write-side frame
(ledger, rate limits — defaults 2/hour, 5/day — dry-run mandatory).
The plugin's primitives are whitelisted to navigation, field filling
(values taken only from the ledger entry), file attachment, form
verification, and screenshots: **there is no submit primitive**, so no
code path can complete a listing. `send` without `--dry-run` is
refused before the ledger or the browser is touched. Category,
condition, and shipping choices stay with the human, which also means
the listing cannot become submittable while they are unset.

### Replies

`reply` is a separate operation type from `post`, with its own rate
limits in `config/rate_limits.json`, and runs through the same gated
frame: ledger, account verification, submit gate, no resend without
reconciliation. Differences from posting:

- A reply draft must name its target (`--target`): a status URL, or a
  bare status ID together with `--author` (the site definition's
  `reply.target_url_template` then builds the URL). The ledger stores
  the target ID, URL, and author.
- Before anything is sent, the core opens the target page and verifies
  that the target post exists there and is by the drafted author. A
  mismatch stops the run before the plugin starts.
- Confirmation reads the target post's conversation page, not the
  author's profile: a reply counts as confirmed when the account's own
  reply is found under the target.
- The target values never reach the plugin. The initial job carries
  only the operation name (`"operation": "reply"`); navigation and
  confirmation use the ledger entry on the core side. Reply plugins
  confirm with the `extract_conversation` RPC instead of
  `extract_profile` (see `local/example_reply.py`).
- New operation types start under a mandatory dry-run period: sends
  stay dry-run only until the operator lifts it after reviewing the
  track record.

### Quotes, reactions, follows

`quote` quotes a target post: it shares the `reply` frame (target and
author verification before sending, confirmation on the target's
conversation page) and stores the quoted post's ID, URL, and author in
the ledger. Media attachments on quotes are not supported yet — the
quote composer renders the quoted card inside the attachment area, so
attachment detection differs from plain posts and the session refuses
media for now.

`reaction` (like / unlike) and `follow` (follow / unfollow) are
**desired-state** operations. A draft declares the wanted end state
(`--state liked|unliked`, `--state following|not_following`); the core
reads the current state from the DOM first, and if it already matches,
the entry goes straight from planned to confirmed
(`note=already_satisfied`) without consuming rate quota. Ambiguous or
missing state markers stop the run (fail-closed). The state markers
themselves are selectors in the site definition, keyed by the state
they prove, so the core stays free of site specifics.

### Photo posts (`igpost`)

`igpost` posts a photo (or several) with a caption on a photo-sharing
site, through the same gated frame: ledger, per-type rate limits
(defaults 5/hour, 20/day), account verification, dry-run first. Images
are attached through the file input via CDP; everything is DOM-based.
The profile registry can hold one expected account per service
(`expected_accounts`), so a profile that posts to two services is
verified against the right account for each.

## note drafts

`tabctl --profile note note draft --title "Title" --body-file article.md`
records the entire UTF-8 file as plain text, including any heading.
`note send` saves a **draft only**. Review and publish manually on note.
Attachments are unsupported. The default limits are two saves per hour
and five per day.

- Start with `note send <id> --dry-run` until the operator approves saves.
  Check the unverified account detector, selectors and edit URL pattern in
  `local/site_profiles.example.json`. Bind submit only to the draft save button.
- Dry-run skips the save click and closes the editor. Autosave may still
  leave a draft. Check the drafts list and remove any leftovers.
- `note reconcile` checks the saved edit URL, draft key and title for
  uncertain saves. Missing URLs require manual review.

## Site definitions and plugins

Extraction selectors, item-ID rules, and posting layouts differ per site,
so they live outside the core:

- `local/site_profiles.json` — site definitions (see
  `local/site_profiles.example.json`). **Local-only**: real site
  definitions are not meant to be committed.
- `local/<plugin>.py` — posting plugins, separate processes speaking
  JSON-RPC with the core. `local/example_post.py` is a harmless sample
  for a local test page.

A site with no definition is handled by a generic fallback; the result
says so and notes that precision may be reduced.

### Plugin settings

A plugin sometimes needs per-site, per-profile assistance data: which
login method an account uses, a reference name for an external
credential store, flow parameters, and which named check detects an
expired session. That data lives in settings files:

- `~/local/plugin_settings/<service>/<profile>.json` (override the root
  with `TABCTL_PLUGIN_SETTINGS`). Local-only, like site definitions;
  this repository ships only `local/plugin_settings.example.json`.
- Directories must be mode `0700` and files `0600`, owned by the
  operating user. The core verifies permissions before reading and
  refuses — without reading the contents — when they are looser.
- The core is the only reader. It checks the file's `account_id` against
  the profile registry (a mismatch stops the run as a file mix-up) and
  hands the plugin only the extracted subset (`login_method`,
  `credential_ref`, `flow`) in its initial job. Plugins never receive
  the file path, and the ledger records only that a settings file was
  used, with its SHA-256 — never its contents.
- Settings files must never contain credential values (passwords,
  tokens, cookies, 2FA seeds). Keys with such names are rejected,
  including hyphenated or compound spellings. A `credential_ref` is a
  name only; gubernator has no mechanism that resolves it.
- If a settings file names a session check (`session.expired_check`)
  defined in the site definition's `session_checks`, the core evaluates
  it while verifying the account. A detected expired session stops the
  profile's operations, records "needs a human" in the ledger, and
  halts posting. Re-login is always a human step; it is never automated.

### Rules for plugin authors

- Never write input you receive — settings values, post bodies, or
  anything passed by the core — to logs, standard error, or the screen.
  The core deliberately keeps such values out of its own ledger; a
  plugin must not reintroduce them.
- Never open settings files (or any core-managed configuration)
  directly. Everything a plugin may use arrives through the core, in
  the initial job or as RPC results.

## Safety notes

- CDP gives full control over the browser, including logged-in sessions.
  Keep the published ports on loopback, reach the machine over SSH, and
  never expose the ports to a LAN or the Internet.
- Browser profiles contain session cookies. The runtime directories are
  git-ignored; treat them as credentials.
- Operate at a human pace and within the terms of the sites you use. The
  rate limits and ledger exist to make that the default, not an option.

## License

Apache License 2.0. See [LICENSE](LICENSE). For the notice about
Chromium and other third-party software, see [NOTICE](NOTICE).

---

# gubernator（日本語）

Chrome DevTools Protocol（CDP）で駆動する、常駐型のブラウザ基盤です。
Docker コンテナの中で headful の Chromium を仮想ディスプレイ上に常駐
させ、CLI（`tabctl`）でタブ操作、描画済み DOM からの構造化抽出、
スクリーンショット（継ぎ合わせによる全画面撮影を含む）、そしてプラグイン
経由の厳重にゲートされた投稿を行います。

名前はラテン語で「舵を取る人、操舵手」の意です。

## なぜ作るか

人や AI エージェントによるブラウザ作業のコストの大半は、「見る→考える
→1手進める」という往復です。gubernator は、型の決まった定型作業をその
往復からスクリプトの実行へ置き換えます。読み取りは DOM を直接読むため
スクリーンショットや OCR を経由しません。スクロール駆動の収集は停止理由
を明示してフィード全体を集め、投稿はコア側のゲート（永続化された台帳、
レート制御、フェイルクローズドなアカウント照合）を通らなければ実行
できません。

仕様と手引きは [docs/CORE-SPEC.md](docs/CORE-SPEC.md)（コアの約束事）、
[docs/MANUAL.md](docs/MANUAL.md)（導入と日常の使い方）、
[docs/PLUGIN-SPEC.md](docs/PLUGIN-SPEC.md)（プラグインの契約）に
あります。AI 直接操作との実測比較は
[docs/TOKEN-COMPARISON.md](docs/TOKEN-COMPARISON.md) です。
第三者ソフトウェアに関する表示は [NOTICE](NOTICE) です。

## 機能

- **マルチプロファイル**：検証つき登録表（`config/profiles.json`）で管理。各プロファイルは専用のブラウザプロセスと CDP ポートを持ち、プロファイル実体はホスト側に永続化される。
- **タブ操作**：常駐ブラウザのタブ一覧・オープン・切り替え。
- **抽出**：現在表示分、スクロール1バッチ（`--scroll`）、フィード全体（`--all`）の構造化抽出（本文・日時・著者・アイテム ID）。停止条件（新規なし／基準 ID 到達／終端／上限）は必ず結果に記録される。
- **撮影**：ビューポート撮影と、実スクロール位置で位置合わせする継ぎ合わせ全画面撮影（`--full`）。固定ヘッダーの二重描画回避と、打ち切りの明示つき。
- **ゲートされた投稿**：永続化台帳（planned → unknown → confirmed / needs_human）、プロファイル単位のレート制御（1時間／1日の二重窓、既定値は `config/rate_limits.json`）、ドライラン、実ページとの照合、全停止スイッチ、フェイルクローズドなアカウント照合。送信は必ずコア経由で、サイトプラグインは別プロセスとして JSON-RPC でコアに依頼するだけの立場に置かれる。リプライ（`reply`）、引用（`quote`）、写真投稿（`igpost`）、note の下書き（`note`）、フリマ出品の下書き（`listing`）は同じ枠組みの上に乗る別の操作種別で、それぞれ専用のレート枠を持ちます。`reaction` と `follow` は、現在の状態を先に確認して、既に望む状態なら何もしない desired state 方式の操作です（後述参照）。
- **読み取り専用の検索**：サイト内キーワード検索（`search`）、商品検索と詳細取得（`asearch`／`adetail`）、市場検索（`msearch`／`ysearch`）。いずれも構造化 JSON を返し、DOM のみを読み、投稿台帳にもレート枠にも触れません。
- **安全な既定値**：CDP と VNC 非常口はホストの loopback にのみ公開。

## 要件

- Docker（Compose プラグインを含む、Linux ホスト）
- プロファイル保持に足るディスク容量

## セットアップ

```sh
git clone <このリポジトリ> gubernator
cd gubernator

# 実行時ディレクトリ（ホスト側の永続状態。コミット対象外）
mkdir -p profile profiles state exports post_media

# 設定
cp config/profiles.example.json config/profiles.json
# config/profiles.json を編集：プロファイル名と、投稿に使うプロファイルの
# 照合先アカウント（service と account_id）を設定する。

# ホスト側 CLI ラッパー
cp host/tabctl ~/bin/tabctl   # など PATH の通った場所へ
chmod +x ~/bin/tabctl

docker compose up -d --build
```

各プロファイルの初回ログインは人の作業です。VNC 非常口（ホストの
`127.0.0.1:5900`）へ SSH トンネルで接続して一度ログインすれば、セッションは
プロファイルディレクトリに永続化されます。

## CLI の使い方

```sh
tabctl [--profile NAME] list
tabctl [--profile NAME] open <url>
tabctl [--profile NAME] activate [filter]
tabctl [--profile NAME] extract [filter] [--scroll | --all]
       [--baseline ID] [--max-scrolls N] [--stall N] [--max-items N]
tabctl [--profile NAME] shot [path] [filter] [--full]
       [--max-height PX] [--max-shots N] [--sticky-top PX]
tabctl post draft --text "..." [--media file1,file2]
tabctl post send <id> [--dry-run]
tabctl post status [--id ID]
tabctl post reconcile
tabctl post halt [--reason "..."] / tabctl post resume
tabctl post limits
tabctl reply draft --target <ステータスURL | ステータスID> [--author ID] --text "..." [--media file1,file2]
tabctl reply send <id> [--dry-run]
tabctl reply status [--id ID]
tabctl reply reconcile
tabctl reply halt [--reason "..."] / tabctl reply resume
tabctl reply limits
tabctl quote draft --target <ステータスURL> --author <ハンドル> --text "..."
tabctl quote send <id> [--dry-run] / quote status / quote reconcile / quote limits
tabctl reaction draft --target <ステータスURL> --author <ハンドル> --state liked|unliked
tabctl reaction send <id> [--dry-run] / reaction status / reaction reconcile / reaction limits
tabctl follow draft --target <ハンドル | URL> --state following|not_following
tabctl follow send <id> [--dry-run] / follow status / follow reconcile / follow limits
tabctl igpost draft --text "..." --media file1[,file2]
tabctl igpost send <id> [--dry-run] / igpost status / igpost reconcile / igpost limits
tabctl listing draft --title "..." --description "..." --price N [--media file1,file2]
tabctl listing send <id> --dry-run / listing status / listing limits

tabctl note draft --title "..." --body-file article.md
tabctl note send <id> [--dry-run]
tabctl note status [--id ID]
tabctl note reconcile
tabctl note halt [--reason "..."] / tabctl note resume
tabctl note limits
tabctl [--profile NAME] search "<クエリ>" [--limit N] [--live] [--max-scrolls N]
tabctl [--profile NAME] asearch "<クエリ>" [--limit N] [--json]
tabctl [--profile NAME] adetail <ASIN | URL> [--json]
tabctl [--profile NAME] msearch "<クエリ>" [--limit N] [--json]
tabctl [--profile NAME] ysearch "<クエリ>" [--limit N] [--json]
```

抽出結果と撮影画像はホスト側の `exports/` に出力されます。

### 検索

`search` は読み取り専用です。ブラウザプロファイルがログイン済みのサイトでキーワード検索を実行し、スクロールしながら結果を集めて、構造化 JSON（投稿 ID・著者・本文・投稿時刻・URL と、ページから取得できる範囲でのいいね／リポスト／リプライ数）で返します。同じ JSON は `exports/` にも保存されます。検索は投稿台帳にもレート枠にも触れません。

- サイト固有の知識はサイト定義の `search` 節に置きます。`{q}` を含む `url_template`（`from:` 等の検索演算子はクエリの一部としてそのまま渡せます）、`--live` で末尾に足す `live_param`、件数の指標名→セレクタの `metrics` です。件数は DOM（要素のテキストや `aria-label`）から読み取って整数化し、ページに出ていない件数は `null` のままにします。
- アカウントの扱いは書き込み系より意図的に弱くしてあります。想定と違うアカウントでログインしていても検索は実行し、結果 JSON に不一致を記録（`account.match: false`）して標準エラーに警告を出します。

### 商品検索と市場検索

`asearch`／`adetail` と `msearch`／`ysearch` は、商品カタログサイトと2つの市場サイト向けの読み取り専用検索です。形は `search` と同じで、使い捨てタブで DOM から生文字列だけを集め、価格・評価・入札数・残り時間のパースと正規化は Python 側で行います。結果は構造化 JSON（タイトル、価格、ID／ASIN、URL、売り切れ印や入札状態）です。1回の検索で読むのは結果1ページのみで、ページネーションは辿りません。チャレンジ画面やエラーページに当たったら、突破せずに停止します。

## フリマ出品の下書き

`listing` は書き込み系の枠組み（台帳、レート枠＝既定 2件/時・5件/日、dry-run 必須）の上で市場の出品を準備します。プラグインのプリミティブは、遷移・フィールド入力（値は台帳のエントリからのみ）・ファイル添付・フォーム検証・スクリーンショットのホワイトリストに限定され、**送信（submit）プリミティブ自体が存在しない**ため、出品を確定させるコード経路はありません。`send` は `--dry-run` 無しでは台帳・ブラウザに触れる前に拒否されます。カテゴリ・状態・配送方法は人が選ぶ前提で、未設定の間は出品ボタン自体も有効になりません。

### リプライ

`reply` は `post` とは別の操作種別で、`config/rate_limits.json` に専用のレート枠を持ち、台帳・アカウント照合・送信ゲート・照合なし再送禁止という同じゲートの枠組みを通ります。投稿との違いは次のとおりです。

- リプライの下書きには対象の指定（`--target`）が必須です。ステータス URL、またはステータス ID と `--author` の組み合わせ（URL はサイト定義の `reply.target_url_template` から組み立てます）。台帳には対象の ID・URL・著者を保持します。
- 送信前に、コアが対象ページを開いて「対象ポストが実在し、著者が下書きどおりであること」を確認します。不一致ならプラグインを起動する前に止まります。
- 完了確認は自プロフィールではなく、対象ポストの会話ページで行います。対象の下に自アカウントの返信が見つかれば confirmed です。
- 対象の値はプラグインに渡りません。初期ジョブに載るのは操作種別名（`"operation": "reply"`）だけで、遷移と照合はコアが台帳の値で行います。リプライ用プラグインは確認に `extract_profile` でなく `extract_conversation` RPC を使います（`local/example_reply.py` 参照）。
- 新しい操作種別は dry-run 必須期間から始まります。実績を見て運用者が解除するまで、送信はドライランだけに制限されます。

### 引用・反応・フォロー

`quote` は対象ポストの引用です。`reply` と同じ枠組み（送信前の対象・著者確認、完了確認は対象の会話ページ）に乗り、台帳には引用元の ID・URL・著者を保持します。引用へのメディア添付は未対応です。引用コンポーザは引用カードを attachments 領域に描画するため添付の判定が通常投稿と異なり、現在のセッションはメディア付きを明示的に拒否します。

`reaction`（いいね／解除）と `follow`（フォロー／解除）は **desired state 方式**の操作です。下書きで望む最終状態を宣言し（`--state liked|unliked`、`--state following|not_following`）、コアは先に現在の状態を DOM で確認します。既に一致していれば台帳を planned → confirmed（note=already_satisfied）へ進め、レート枠は消費しません。状態の印が曖昧・複数・不在の場合はフェイルクローズドで停止します。状態の印そのものはサイト定義側のセレクタ（状態をキーとする）で、コアはサイト固有の知識を持ちません。

### 写真投稿（`igpost`）

`igpost` は写真共有サイトへの画像＋キャプションの投稿で、同じゲートの枠組み（台帳、種別ごとのレート枠＝既定 5件/時・20件/日、アカウント照合、dry-run 先行）に乗ります。画像は CDP のファイル入力操作で添付し、操作は全て DOM ベースです。登録表はサービス別の想定アカウント（`expected_accounts`）を持てるため、2つのサービスへ投稿するプロファイルでもサービスごとに正しいアカウントで照合できます。

## note の下書き

`tabctl --profile note note draft --title "題名" --body-file article.md` で、UTF-8 ファイルの全文を見出し行も含めて台帳に記録します。本文はプレーンテキストとして入力します。`note send` は**下書き保存まで**です。内容の最終確認と公開は本人が note 上で行ってください。添付には対応していません。保存上限は既定で1時間に2件、1日に5件です。

- 運用者が実保存を許可するまでは `note send <id> --dry-run` のみを使います。`local/site_profiles.example.json` のアカウント判定、セレクタ、編集 URL 形式は未検証です。ログイン後に確認し、submit は「下書き保存」だけに一致させてください。
- dry-run は保存ボタンを押さずにエディタを閉じます。自動保存で下書きが残る可能性があるため、終了後は下書き一覧を目視確認し、残っていれば削除してください。
- 保存結果が不明な場合は `note reconcile` で編集 URL のキーとタイトルを再照合します。URL が記録されていない場合は手動確認が必要です。

## サイト定義とプラグイン

抽出セレクタ、アイテム ID の規則、投稿画面の構造はサイトごとに違うため、
コアの外に置きます。

- `local/site_profiles.json` — サイト定義（例は `local/site_profiles.example.json`）。**ローカル専用**で、実サイトの定義をコミットする想定ではありません。
- `local/<plugin>.py` — 投稿プラグイン。別プロセスとしてコアと JSON-RPC で通信します。`local/example_post.py` はローカルのテストページ向けの無害なサンプルです。

定義の無いサイトは汎用フォールバックで扱い、その旨と精度低下の可能性を結果に明示します。

### プラグイン設定ファイル

プラグインがサイト・プロファイルごとの補助情報を必要とする場合（ログイン方式の種別、外部の資格情報ストアへの参照名、フローのパラメータ、セッション切れ判定の名前）があります。その置き場所が設定ファイルです。

- `~/local/plugin_settings/<service>/<profile>.json`（ルートは環境変数 `TABCTL_PLUGIN_SETTINGS` で差し替え可能）。サイト定義と同じくローカル専用で、このリポジトリには `local/plugin_settings.example.json` のみを含みます。
- ディレクトリは `0700`、ファイルは `0600`、所有者は運用ユーザー本人。コアは読み取り前にパーミッションを検証し、緩い場合は**内容を読まずに**拒否します。
- 読み取りはコアだけが行います。ファイル内の `account_id` をプロファイル登録表と照合し（不一致はファイルの取り違えとして停止）、プラグインへは抽出済みの部分集合（`login_method`、`credential_ref`、`flow`）だけを初期ジョブで渡します。ファイルパスはプラグインに渡りません。台帳には「設定を使った」という事実と SHA-256 だけを記録し、内容は記録しません。
- 設定ファイルに資格情報の値（パスワード、トークン、cookie、2要素認証の種など）を入れてはいけません。そのような名前のキーは、ハイフン表記や複合名も含めて拒否されます。`credential_ref` は参照名のみで、gubernator がそれを実体へ解決する仕組みはありません。
- 設定がサイト定義の `session_checks` にある判定名を `session.expired_check` で参照している場合、コアはアカウント照合の過程でその判定を評価します。セッション切れを検知したら、そのプロファイルの操作を止め、台帳に「要・人の手」と記録し、投稿を全停止します。再ログインは常に人の手で行い、自動化はしません。

### プラグイン作成時の制約

- コアから受け取った入力（設定値、投稿本文、その他コア経由で渡された値）を、ログ・標準エラー・画面へ出力してはいけません。コアが台帳に残さないようにしている値を、プラグイン側で残してはいけません。
- 設定ファイル（およびコアが管理する設定）を直接開いてはいけません。プラグインが使ってよいものは、初期ジョブと RPC の結果としてコアから渡されたものだけです。

## 安全上の注意

- CDP はログイン済みセッションを含むブラウザの完全な制御権です。公開ポートは loopback に閉じ、到達は SSH 経由に限定し、LAN やインターネットへ晒さないでください。
- ブラウザプロファイルにはセッション cookie が含まれます。実行時ディレクトリは git 管理外ですが、資格情報として扱ってください。
- 利用は人間の常識的なペースで、対象サイトの規約の範囲内で。レート制御と台帳は、それを既定の動作にするための仕組みです。

## ライセンス

Apache License 2.0。[LICENSE](LICENSE) を参照してください。
Chromium など第三者ソフトウェアに関する表示は [NOTICE](NOTICE) を
参照してください。
