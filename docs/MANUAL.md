# gubernator — User Manual

How to install gubernator, register browser profiles, log in, and use
`tabctl` day to day. The core's guarantees are specified in
[CORE-SPEC.md](CORE-SPEC.md); if you write plugins, read
[PLUGIN-SPEC.md](PLUGIN-SPEC.md) as well.

> 日本語版は後半にあります。

## 1. Requirements

- A Linux host with Docker and the Compose plugin.
- Enough disk for the browser profile(s) you keep (profiles accumulate
  cookies, cache, and site data).
- An SSH path to the host: the CDP and VNC ports are published on the
  host's loopback only, by design.

### Chromium and its license

gubernator does not include or redistribute Chromium; it drives a
Chromium browser over the Chrome DevTools Protocol (CDP). In the
provided setup, Chromium is obtained as the Debian `chromium` package,
which the Dockerfile installs from the Debian repositories when the
image is built. Chromium is a separate work of The Chromium Authors
under a BSD-style license; its terms are Chromium's own, and the
package's copyright and license notices ship inside the image at
`/usr/share/doc/chromium/copyright`. If you replace the browser with
your own build or another Chromium distribution, that distribution's
license terms apply to the browser. See also the repository's `NOTICE`
file.

## 2. What runs where

- A Docker container (Debian) runs a virtual display (Xvfb, 1600×1000),
  a window manager, and one headful Chromium per registered profile.
- A supervisor inside the container starts the display, the browsers,
  and localhost forwarders. Browsers are launched with software GPU
  rendering flags (ANGLE/SwiftShader) so WebGL/WebGPU-dependent pages
  and editors work on the virtual display.
- Ports published on the host, loopback only: `127.0.0.1:9222` (CDP of
  the `main` profile, when a `main` profile is registered) and
  `127.0.0.1:5900` (VNC emergency port). Other profiles' CDP ports
  exist only inside the container; `tabctl` reaches them for you.
- Persistent state lives on the host in bind-mounted directories, so
  rebuilding the container loses nothing: `profile/` and `profiles/`
  (browser profiles), `state/` (the posting ledger and halt flag),
  `exports/` (extraction and screenshot output), `post_media/`
  (attachments, read-only to the container), `config/` (registry and
  rate limits, read-only to the container), `scripts/` and `local/`
  (code, site definitions, plugins).

## 3. Setup

```sh
git clone <this repository> gubernator
cd gubernator

# Runtime directories (host-side persistent state; never committed)
# The container runs as UID 1000, so make sure the host-side
# directories you bind-mount (profile/, profiles/, state/, exports/,
# local/, post_media/) are writable by UID 1000.
mkdir -p profile profiles state exports post_media

# Configuration
cp config/profiles.example.json config/profiles.json
# Edit config/profiles.json (see §4).

# Host-side CLI wrapper
cp host/tabctl ~/bin/tabctl   # or anywhere on your PATH
chmod +x ~/bin/tabctl

docker compose up -d --build
```

Then register at least one site definition and plugin under `local/`
if you want posting or site-specific extraction; the repository ships
generic examples (`local/site_profiles.example.json`,
`local/example_*.py`) that you adapt locally. Real site definitions
and plugins are local-only files and are not meant to be committed.

## 4. The profile registry

`config/profiles.json` lists the browser profiles the supervisor
starts. Format:

```json
{
  "profiles": [
    {
      "name": "main",
      "user_data_dir": "/home/op/.browser-profile",
      "cdp_port": 9222,
      "expected_account": {"service": "example", "account_id": "alice"}
    },
    {
      "name": "second",
      "user_data_dir": "/home/op/profiles/second",
      "cdp_port": 9225,
      "expected_account": null
    }
  ]
}
```

Rules the loader enforces (an invalid registry refuses to start):

- `name`: non-empty, unique, no `:`. The profile named `main` is
  special: it must use CDP port 9222 and the main profile directory
  `/home/op/.browser-profile`.
- `user_data_dir`: absolute path. Non-main profiles must live under
  `/home/op/profiles/`, but the directory name does not have to match
  the profile name; directories of different profiles must not
  overlap. On the host these correspond to `profile/` (main) and
  `profiles/<name>/`.
- `cdp_port`: unique integer 1–65535, except the reserved ports 5900,
  5901, and 9223.
- `expected_account`: required key; `{"service": ..., "account_id":
  ...}` or `null`. This is the account the core verifies before
  posting with this profile. `null` alone means the profile cannot
  post — but if `expected_accounts` (below) is present, the profile
  can still use `reply` / `quote` / `igpost` / `reaction` / `follow`
  for the listed services; the primary account is what `post`,
  `note`, and `listing` require.
- `expected_accounts` (optional): a list of `{service, account_id}`,
  at most one per service, for profiles that post to more than one
  service. If present, it must include the primary `expected_account`
  (when that is non-null).
- If `config/profiles.json` is missing entirely, a single `main`
  profile with no expected account is assumed.

Changes take effect when the container (or the supervisor) restarts.
Note the split: `tabctl` re-reads the registry on every run, so
account and account-selection changes apply immediately; only the
set of browsers the supervisor starts is picked up at supervisor
restart.

## 5. First login (a human task)

Login is never automated. For each profile:

1. Forward the VNC port over SSH, e.g.
   `ssh -N -L 5900:127.0.0.1:5900 <host>`, and connect a VNC client to
   `localhost:5900`. (The VNC port has no password of its own — the
   SSH tunnel is the protection. Never expose it directly.)
2. In the profile's browser window, log in to the site(s) as usual,
   including any confirmation codes.
3. Log in as the account you declared in `expected_account` for that
   profile. Posting verifies the logged-in account against the
   registry and refuses on any mismatch.

The session persists in the profile directory across restarts. When a
session expires later, the core stops and asks for a human re-login
the same way; it never tries to log in by itself. Automatic expiry
detection only happens when a session check is configured for the
site (PLUGIN-SPEC.md §5.3); without one, an expired session surfaces
as an account-verification failure instead.

## 6. Everyday commands

`tabctl` runs the CLI inside the container. `--profile NAME` selects a
profile (default: the first entry in the registry).

### Tabs, extraction, screenshots

```sh
tabctl [--profile NAME] list
tabctl [--profile NAME] open <url>
tabctl [--profile NAME] activate [filter]
tabctl [--profile NAME] extract [filter] [--scroll | --all]
       [--baseline ID] [--max-scrolls N] [--stall N] [--max-items N]
tabctl [--profile NAME] shot [path] [filter] [--full]
       [--max-height PX] [--max-shots N] [--sticky-top PX]
```

- `extract` writes results to a Markdown file under `exports/`. The
  output depends on the mode and the site definition: a plain
  extraction yields the items' text and timestamps, while scroll-mode
  summaries also include item IDs and URLs. `--scroll` collects the
  initial batch plus up to N further scroll batches (`--max-scrolls`,
  default 10); `--all` keeps scrolling until a stop condition (no new
  items for N rounds / baseline ID reached / end of feed / caps) —
  the stop reason is always recorded in the output. `--baseline ID`
  does not search for the item; it sets the stop threshold — scrolling
  stops when an unpinned numeric ID less than or equal to the
  baseline is encountered (with an author match, when one is
  configured). The exact baseline ID itself need not appear.
  Baselines advance only on complete runs.
- `shot --full` stitches a full-page screenshot from measured scroll
  positions; if a cap is hit, the output says so (`truncated`).
- If a site definition matches the current URL, extraction uses its
  selectors; otherwise a generic fallback runs. The fallback is
  explicitly marked only in `--all` results.

### Read-only searches

```sh
tabctl [--profile NAME] search "<query>" [--limit N] [--live] [--max-scrolls N]
tabctl [--profile NAME] asearch "<query>" [--limit N] [--json]
tabctl [--profile NAME] adetail <ASIN | URL> [--json]
tabctl [--profile NAME] msearch "<query>" [--limit N] [--json]
tabctl [--profile NAME] ysearch "<query>" [--limit N] [--json]
```

These never touch the ledger or rate limits. `search` outputs JSON
by default; `asearch`, `adetail`, `msearch`, and `ysearch` output
human-readable text by default and JSON with `--json`. `search` runs
on a site the profile is logged into (query operators such as `from:`
pass through); the soft account check compares only the primary
`expected_account`, and only when the site has account-check
configuration — otherwise the result's `match` stays `null` (for
example on profiles that have only secondary accounts). A mismatch
is reported in the result but does not stop the search. The others
use a throwaway tab, read one
results page, and stop — rather than bypass — on a challenge or
error page.

### Posting workflow

Write operations share the same subcommands (shown for `post`;
replace with `reply`, `quote`, `igpost`, `note`, `reaction`,
`follow`). Exceptions: `listing` has no `reconcile`, and its `send`
requires `--dry-run`:

```sh
tabctl post draft --text "..." [--media file1,file2]   # prints the draft ID
tabctl post send <id> --dry-run                        # full rehearsal, no send
tabctl post send <id>                                  # real send
tabctl post status [--id ID]                           # ledger entries as JSON
tabctl post reconcile                                  # settle unknown entries
tabctl post limits                                     # halt state + rate usage
tabctl post halt [--reason "..."] / tabctl post resume
```

Typical flow:

1. Put attachment files under `post_media/` (host side) if needed;
   drafts reference them by relative path.
2. `draft` — prints the new entry's ID. Drafting checks the registry
   account and the operation's rate-limit configuration, and also
   validates the operation-specific draft fields (targets, desired
   states, attachments, prices, and so on).
3. `send <id> --dry-run` — rehearses the plugin-side flow except the
   final click. Note the limits: a dry-run skips the rate-capacity
   check, reservation, the real submit gate, and confirmation, so a
   passing dry-run does not guarantee a real send will pass those
   steps. New operation types stay in this step until you lift the
   dry-run restriction (CORE-SPEC.md §6). `listing` never leaves this
   step: it prepares the form and verifies it, and cannot submit.
4. `send <id>` — reserves quota, runs the plugin through the core's
   gates, and confirms against the live page. The output is the final
   ledger entry as JSON. If confirmation fails, the command exits
   with an error *after* updating the ledger — check `status` to see
   the recorded outcome.
5. If the result is `unknown` (confirmation could not complete), do
   **not** re-send. Run `reconcile` later; it either confirms the
   entry or parks it as `needs_human` for you to inspect. Reconcile
   itself can abort on infrastructure, account, or settings failures,
   leaving the entry `unknown`.

Operation-specific draft arguments:

- `reply draft --target <status URL | ID> [--author ID] --text "..."` —
  the target is mandatory; with a bare ID, `--author` is required
  unless it can be derived from the URL.
- `quote draft --target <status URL | ID> [--author <handle>] --text "..."` —
  a bare ID is accepted too, and `--author` is optional when it can be
  derived from the URL. Media attachments are not supported for
  quotes yet.
- `reaction draft --target <status URL> --author <handle> --state liked|unliked`
- `follow draft --target <handle | URL> --state following|not_following`
- `igpost draft --text "..." --media file1[,file2]` — media is required.
- `note draft --title "..." --body-file article.md` — the file's full
  UTF-8 text becomes the body stored in the ledger, verbatim. When the
  body is typed into the editor, CRLF line endings are converted to
  LF and the text is split into paragraphs on blank lines (with an
  Enter keypress between paragraphs), so byte-identical input is
  not guaranteed. Whether `note send` saves a draft depends on the
  site definition binding its `submit` selector to the draft-save
  control (PLUGIN-SPEC.md §3.4) — verify that binding for your
  definition; publishing is always a manual step on the service.
- `listing draft --title "..." --description "..." --price N [--media ...]`

## 7. Reading the ledger and limits

`status` prints ledger entries as JSON. Fields worth watching:

- `state` — `planned` (drafted, not sent), `unknown` (reserved, with
  the outcome not yet confirmed — check `history` for
  `submit_attempted`, or `action_attempted` for reaction/follow, to
  see whether an attempt was actually made),
  `confirmed` (found on the live page), `needs_human` (could not be
  settled automatically; inspect it), `failed` (refused or failed
  before any submit attempt).
- `history` — every transition with timestamp and note (`draft`,
  `reserved`, `submit_attempted` — `action_attempted` for
  reaction/follow — `confirmed`, `reconciled`,
  `dry_run`, `already_satisfied`, `session_expired`, …). This is the
  audit trail.
- `submitted_at` — when quota was reserved; `status_id` /
  `status_url` — where the confirmed post lives.

`limits` prints the global halt state (`halted`; `reason` and `at`
appear once a halt — or a resume — has been recorded) and, for every
operation type, the current usage against the hour/day limits for
the selected profile, e.g. `"hour": {"used": 1, "limit": 5}`.
Remember that `unknown` entries already count as used.

## 8. Troubleshooting

- **"Posting halted: …"** — Check `limits` for the reason. Causes:
  an operator halt, a plugin `signal` (the site showed a warning or a
  lock), a detected expired session, or 3 consecutive execution
  failures. Fix the cause, then `<op> resume`.
- **Entry stuck in `unknown`** — Run `<op> reconcile`. If it becomes
  `needs_human`, check the site manually for the post; the ledger's
  `history` shows what was attempted. Never re-send an `unknown`
  entry — the core refuses a duplicate send under the same submission
  key (profile + operation + the content/target identity) while one
  is unknown, by design. The same text sent to a different target is
  a different key.
- **`needs_human` with note `session_expired`** — The login session
  expired. Re-login by hand over VNC (§5), then `resume`.
- **"Account verification failed"** — The browser is logged in as a
  different account than the registry expects for that profile (or
  logged out). Check who is logged in via VNC and compare with
  `config/profiles.json`. Verification is fail-closed: it also trips
  when the site's layout changed and the account check no longer
  finds the account — in that case the site definition's
  `account_check` needs updating (PLUGIN-SPEC.md §5.2).
- **"Rate limit reached"** — The profile used its hour/day quota for
  that operation type (remember `unknown` counts). Wait for the
  window to pass, or raise the limits in `config/rate_limits.json`
  (the file is re-read on each run; no restart needed).
- **"Plugin timed out" / plugin errors** — The plugin exceeded the
  session timeout (default 120 s) or exited abnormally; the entry's
  recorded state tells you whether an attempt was made (if the
  history shows `submit_attempted` — or `action_attempted` for
  reaction/follow — reconcile; do not re-send).
  Plugin stderr is shown on the terminal where `tabctl` ran.
- **Search stops with a challenge/error** — The site presented a
  challenge page. Challenge detection exists in `asearch`, `msearch`,
  and `ysearch`; those stop instead of bypassing it. The generic
  `search` has no challenge detection — a challenge page there
  surfaces as an ordinary empty or failed result. Try again later
  from the logged-in browser.
- **note dry-run left a draft behind** — The editor's autosave may
  create a draft even when the save click is skipped. Check the
  service's draft list after dry-runs and delete leftovers.
- **Browser window missing / desktop issues** — Use the VNC emergency
  port to look at the virtual desktop directly. Restarting the
  container restores all registered browsers; profiles and state are
  on the host and survive.

## 9. Safety notes

- CDP gives full control over the browser, including logged-in
  sessions. Keep the published ports on loopback, reach the machine
  over SSH, and never expose the ports to a LAN or the Internet.
- Browser profiles contain session cookies. The runtime directories
  are git-ignored; treat them as credentials.
- Operate at a human pace and within the terms of the sites you use.
  The rate limits and ledger exist to make that the default, not an
  option.

---

# 説明書（日本語）

gubernator の導入、ブラウザプロファイルの登録、ログイン、そして
`tabctl` の日常的な使い方を説明します。コアの保証する仕様は
[CORE-SPEC.md](CORE-SPEC.md)、プラグインを作成する場合は
[PLUGIN-SPEC.md](PLUGIN-SPEC.md) も参照してください。

## 1. 前提環境

- Docker と Compose プラグインのある Linux ホスト。
- 保持するブラウザプロファイルに足るディスク（プロファイルには
  cookie、キャッシュ、サイトのデータが蓄積します）。
- ホストへの SSH 経路。CDP と VNC のポートは設計上ホストの
  loopback にのみ公開されます。

### Chromium とそのライセンス

gubernator は Chromium を含まず、再配布もしません。Chrome DevTools
Protocol（CDP）経由で Chromium ブラウザを操作するものです。同梱の
構成では、Chromium は Debian の `chromium` パッケージとして、Dockerfile
がイメージ構築時に Debian のリポジトリから導入します。Chromium は
The Chromium Authors による独立した著作物で、BSD スタイルのライセンス
の下にあります。その条件は Chromium 自身のもので、パッケージの著作権・
ライセンス表示はイメージ内の `/usr/share/doc/chromium/copyright` に
含まれます。ブラウザを自前ビルドや別の Chromium ディストリビューション
に差し替える場合、ブラウザにはそのディストリビューションのライセンス
条件が適用されます。リポジトリの `NOTICE` ファイルも参照してください。

## 2. 何がどこで動くか

- Docker コンテナ（Debian）の中で、仮想ディスプレイ（Xvfb、
  1600×1000）、ウィンドウマネージャ、登録プロファイルごとに1つの
  headful Chromium が動きます。
- コンテナ内の supervisor がディスプレイ、ブラウザ群、localhost
  フォワーダを起動します。ブラウザはソフトウェア GPU 描画フラグ
  （ANGLE／SwiftShader）付きで起動し、WebGL／WebGPU に依存する
  ページやエディタも仮想ディスプレイ上で動きます。
- ホストに公開されるポートは loopback のみで、`127.0.0.1:9222`
  （`main` プロファイルが登録されている場合の、その CDP）と
  `127.0.0.1:5900`（VNC 非常口）です。他のプロファイルの CDP
  ポートはコンテナ内にだけ存在し、`tabctl` が代わりに到達します。
- 永続状態はホスト側の bind mount にあるため、コンテナを作り直して
  も失われません。`profile/` と `profiles/`（ブラウザプロファイル）、
  `state/`（投稿台帳と停止フラグ）、`exports/`（抽出と撮影の出力）、
  `post_media/`（添付。コンテナからは読み取り専用）、`config/`
  （登録表とレート枠。コンテナからは読み取り専用）、`scripts/` と
  `local/`（コード、サイト定義、プラグイン）です。

## 3. セットアップ

```sh
git clone <このリポジトリ> gubernator
cd gubernator

# 実行時ディレクトリ（ホスト側の永続状態。コミット対象外）
# コンテナは UID 1000 で動くため、bind mount するホスト側
# ディレクトリ（profile/、profiles/、state/、exports/、local/、
# post_media/）は UID 1000 が書ける所有にしておくこと
mkdir -p profile profiles state exports post_media

# 設定
cp config/profiles.example.json config/profiles.json
# config/profiles.json を編集（§4 参照）

# ホスト側 CLI ラッパー
cp host/tabctl ~/bin/tabctl   # など PATH の通った場所へ
chmod +x ~/bin/tabctl

docker compose up -d --build
```

投稿やサイト固有の抽出を使いたい場合は、`local/` にサイト定義と
プラグインを置きます。リポジトリには汎用の例
（`local/site_profiles.example.json`、`local/example_*.py`）が入って
いるので、それを手元で適応させてください。実サイトの定義とプラグイン
はローカル専用ファイルで、コミットする想定ではありません。

## 4. プロファイル登録表

`config/profiles.json` は supervisor が起動するブラウザプロファイル
の一覧です。形式は次のとおりです。

```json
{
  "profiles": [
    {
      "name": "main",
      "user_data_dir": "/home/op/.browser-profile",
      "cdp_port": 9222,
      "expected_account": {"service": "example", "account_id": "alice"}
    },
    {
      "name": "second",
      "user_data_dir": "/home/op/profiles/second",
      "cdp_port": 9225,
      "expected_account": null
    }
  ]
}
```

ローダーが強制するルール（不正な登録表は起動を拒否します）：

- `name`：空でなく一意で、`:` を含まないこと。`main` という名前は
  特別で、CDP ポート 9222 とメインプロファイルのディレクトリ
  `/home/op/.browser-profile` を使う必要があります。
- `user_data_dir`：絶対パス。main 以外は `/home/op/profiles/` の
  下に置きますが、ディレクトリ名がプロファイル名と一致する必要は
  ありません。プロファイル同士でディレクトリが重なってはいけません。
  ホスト側では `profile/`（main）と `profiles/<名前>/` に対応します。
- `cdp_port`：一意な 1〜65535 の整数。ただし予約済みの 5900、5901、
  9223 は使えません。
- `expected_account`：必須キー。`{"service": ..., "account_id": ...}`
  か `null`。そのプロファイルで投稿する前にコアが照合するアカウント
  です。単独で `null` の場合は投稿できませんが、`expected_accounts`
  （下記）があれば、列挙したサービスについては `reply`／`quote`／
  `igpost`／`reaction`／`follow` を使えます。主のアカウントが要る
  のは `post`、`note`、`listing` です。
- `expected_accounts`（任意）：複数のサービスへ投稿するプロファイル
  向けの `{service, account_id}` のリスト（サービスごとに最大1件）。
  置く場合は、主の `expected_account`（非 null のとき）を含む必要が
  あります。
- `config/profiles.json` 自体が無い場合は、想定アカウント無しの
  `main` 1件だけがあるものとして扱います。

変更はコンテナ（または supervisor）の再起動で反映されます。
ただし内訳に注意してください。`tabctl` は登録表を実行のたびに
読み直すため、アカウントやアカウント選択の変更は即時反映されます。
supervisor の再起動時に拾われるのは、起動するブラウザの集合だけ
です。

## 5. 初回ログイン（人の手で行う作業）

ログインは決して自動化しません。プロファイルごとに次を行います。

1. SSH で VNC ポートを転送します（例：
   `ssh -N -L 5900:127.0.0.1:5900 <ホスト>`）。VNC クライアントで
   `localhost:5900` に接続してください。（VNC ポート自体にはパスワード
   が無く、SSH トンネルが防御です。直接晒さないでください。）
2. そのプロファイルのブラウザウィンドウで、通常どおりサイトに
   ログインします（確認コードの入力も含みます）。
3. そのプロファイルの `expected_account` に宣言したアカウントで
   ログインしてください。投稿時はログイン中アカウントを登録表と
   照合し、不一致なら拒否します。

セッションはプロファイルディレクトリに永続化され、再起動をまたぎ
ます。後でセッションが切れた場合、コアは停止して人の手による再ログイン
を求めます。自動でログインを試みることはありません。セッション
切れの自動検知は、そのサイトにセッション判定が設定されている場合
だけです（PLUGIN-SPEC.md §5.3）。設定が無ければ、切れはアカウント
照合の失敗として現れます。

## 6. 日常のコマンド

`tabctl` はコンテナ内の CLI を実行します。`--profile NAME` で
プロファイルを選べます（既定は登録表の先頭）。

### タブ・抽出・撮影

```sh
tabctl [--profile NAME] list
tabctl [--profile NAME] open <url>
tabctl [--profile NAME] activate [filter]
tabctl [--profile NAME] extract [filter] [--scroll | --all]
       [--baseline ID] [--max-scrolls N] [--stall N] [--max-items N]
tabctl [--profile NAME] shot [path] [filter] [--full]
       [--max-height PX] [--max-shots N] [--sticky-top PX]
```

- `extract` は結果を `exports/` 配下の Markdown ファイルに出力
  します。出力内容はモードとサイト定義に依存します。通常の抽出は
  アイテムの本文と日時で、スクロール系の要約にはアイテム ID と
  URL も入ります。`--scroll` は初期バッチに加えて最大 N バッチ分
  （`--max-scrolls`、既定10）まで、`--all` は停止条件（新規なし
  N 回連続／基準 ID 到達／フィードの終端／上限）に当たるまで収集
  し続けます。停止理由は必ず出力に記録されます。`--baseline ID` は
  そのアイテムを探しに行くのではなく、停止の閾値を設定するもの
  です。固定されていない数値 ID で基準以下（基準を含む）のものに
  出会うとスクロールが止まります（著者の照合が設定されている
  場合はその一致も必要です）。基準 ID 自体が現れる必要はありま
  せん。基準は完走したときにだけ前進します。
- `shot --full` は実スクロール位置で位置合わせした全画面撮影を
  継ぎ合わせます。上限に達した場合はその旨（`truncated`）が明示
  されます。
- 現在の URL に一致するサイト定義があればそのセレクタで抽出し、
  無ければ汎用フォールバックで処理します。フォールバックである
  ことの明示は `--all` の結果だけです。

### 読み取り専用の検索

```sh
tabctl [--profile NAME] search "<クエリ>" [--limit N] [--live] [--max-scrolls N]
tabctl [--profile NAME] asearch "<クエリ>" [--limit N] [--json]
tabctl [--profile NAME] adetail <ASIN | URL> [--json]
tabctl [--profile NAME] msearch "<クエリ>" [--limit N] [--json]
tabctl [--profile NAME] ysearch "<クエリ>" [--limit N] [--json]
```

いずれも台帳にもレート枠にも触れません。`search` は既定で JSON を
出力し、`asearch`、`adetail`、`msearch`、`ysearch` は既定が人間
可読テキストで、`--json` で JSON になります。`search` はプロファイル
がログイン済みのサイトで実行します（`from:` 等の検索演算子はその
まま渡せます）。ソフトなアカウント照合は主の `expected_account`
だけを対象とし、そのサイトにアカウント照合の設定がある場合だけ
行われます。それ以外では結果の `match` は `null` のままです
（副アカウントだけを持つプロファイルなど）。不一致があっても
検索は実行し、不一致は結果に記録されます。他の検索は使い捨て
タブで結果1ページだけを読み、チャレンジ画面やエラーページでは
突破せずに停止します。

### 投稿の流れ

書き込み系の操作は同じサブコマンドを持ちます（以下は `post` の
例。`reply`、`quote`、`igpost`、`note`、`reaction`、`follow` に
読み替えてください）。例外として、`listing` には `reconcile` が
無く、`send` には `--dry-run` が必須です。

```sh
tabctl post draft --text "..." [--media file1,file2]   # 下書き ID を表示
tabctl post send <id> --dry-run                        # 本番相当のリハーサル（送信なし）
tabctl post send <id>                                  # 実送信
tabctl post status [--id ID]                           # 台帳エントリを JSON で表示
tabctl post reconcile                                  # unknown のエントリを決着させる
tabctl post limits                                     # 停止状態とレート枠の使用量
tabctl post halt [--reason "..."] / tabctl post resume
```

典型的な流れ：

1. 添付ファイルが要る場合はホスト側の `post_media/` に置きます。
   下書きからは相対パスで参照します。
2. `draft` — 新しいエントリの ID を表示します。ここでは登録表の
   アカウントと、その操作のレート枠設定に加えて、操作固有の下書き
   項目（対象、望む状態、添付、価格など）も検証します。
3. `send <id> --dry-run` — 最終クリック以外のプラグイン側のフローを
   リハーサルします。限界に注意してください。ドライランはレート枠
   の確認、確保、本物の送信ゲート、完了確認を省くため、ドライラン
   の成功は実送信でそれらの段階を通ることを保証しません。新しい
   操作種別は、運用者が dry-run 必須期間を解除するまでこの段階に
   留めます（CORE-SPEC.md §6）。`listing` はこの段階から先へは
   進みません。フォームを準備して検証するところまでで、送信は
   できません。
4. `send <id>` — 枠を確保し、コアのゲートを通してプラグインを実行
   し、実ページで照合します。出力は最終的な台帳エントリの JSON
   です。完了確認に失敗した場合、コマンドは台帳を更新した*後*に
   エラー終了します。記録された結果は `status` で確認してください。
5. 結果が `unknown`（完了確認まで至らなかった）になったら、**再送
   しないでください**。後で `reconcile` を実行すると、確定するか
   `needs_human` として人の確認に回ります。reconcile 自体も、基盤・
   アカウント・設定の失敗で中断し、エントリが `unknown` のまま
   残ることがあります。

操作固有の下書き引数：

- `reply draft --target <ステータスURL | ID> [--author ID] --text "..."` —
  対象は必須です。素の ID の場合は `--author` が必須ですが、URL から
  導ける場合は任意です。
- `quote draft --target <ステータスURL | ID> [--author <ハンドル>] --text "..."` —
  素の ID も受理し、`--author` は URL から導ける場合は任意です。
  引用へのメディア添付は未対応です。
- `reaction draft --target <ステータスURL> --author <ハンドル> --state liked|unliked`
- `follow draft --target <ハンドル | URL> --state following|not_following`
- `igpost draft --text "..." --media file1[,file2]` — メディアは必須です。
- `note draft --title "..." --body-file article.md` — ファイルの UTF-8
  全文が、台帳に保存される本文になります（verbatim）。エディタへ
  入力する際には CRLF が LF に変換され、空行で段落に分割されて
  段落の間に Enter キーが挟まれるため、バイト同一の入力は保証
  されません。`note send` が下書き保存に
  なるかどうかは、サイト定義の `submit` セレクタが下書き保存の
  コントロールに結び付いているかによります（PLUGIN-SPEC.md
  §3.4）。お使いの定義でその結び付けを確認してください。公開は
  常にサービス上で人が行います。
- `listing draft --title "..." --description "..." --price N [--media ...]`

## 7. 台帳と limits の読み方

`status` は台帳エントリを JSON で表示します。見るべき項目：

- `state` — `planned`（下書き済み・未送信）、`unknown`（確保済み
  で結果が未確定。実際に試行があったかどうかは `history` の
  `submit_attempted`（reaction／follow では `action_attempted`）で
  確認する）、`confirmed`（実ページで確認済み）、`needs_human`
  （自動では決着できなかった。人の確認が必要）、`failed`（送信
  試行の前に拒否・失敗）。
- `history` — 全ての遷移の記録（時刻と note：`draft`、`reserved`、
  `submit_attempted`（reaction／follow では `action_attempted`）、
  `confirmed`、`reconciled`、`dry_run`、`already_satisfied`、
  `session_expired` など）。監査証跡です。
- `submitted_at` — 枠を確保した時刻。`status_id`／`status_url` —
  確定した投稿の所在。

`limits` は全体の停止状態（`halted`。`reason` と `at` は停止
または再開が記録されると現れます）と、選択中のプロファイルに
ついて操作種別ごとの1時間／1日の使用量と上限を表示します
（例：`"hour": {"used": 1, "limit": 5}`）。`unknown` のエントリは
既に使用量に数えられている点に注意してください。

## 8. 困ったとき

- **"Posting halted: …"** — `limits` で理由を確認してください。
  原因は、運用者の停止、プラグインの `signal`（サイト側の警告や
  ロックの表示）、セッション切れの検知、実行失敗3回連続のいずれか
  です。原因を取り除いてから `<操作> resume` を実行します。
- **エントリが `unknown` のまま** — `<操作> reconcile` を実行して
  ください。`needs_human` になったら、サイト上で投稿の有無を人が
  確認します。台帳の `history` に試行の記録があります。`unknown`
  のエントリを再送してはいけません。同じ送信キー（プロファイル＋
  操作＋内容／対象の同一性）の `unknown` がある間の二重送信は、
  設計としてコアが拒否します。別の対象への同じ本文は別のキーに
  なります。
- **`needs_human` で note が `session_expired`** — ログインセッション
  が切れています。VNC で人の手で再ログインし（§5）、`resume` します。
- **"Account verification failed"** — ブラウザが登録表の想定と違う
  アカウントでログインしている（またはログアウトしている）状態
  です。VNC でログイン中アカウントを確認し、`config/profiles.json`
  と比べてください。照合はフェイルクローズドなので、サイトの
  レイアウト変更でアカウント判定が見つからなくなった場合にも
  起きます。その場合はサイト定義の `account_check` の更新が必要です
  （PLUGIN-SPEC.md §5.2）。
- **"Rate limit reached"** — そのプロファイルの、その操作種別の
  1時間／1日の枠を使い切りました（`unknown` も数えます）。窓が
  過ぎるのを待つか、`config/rate_limits.json` の枠を引き上げて
  ください（ファイルは実行のたびに読み直されるため、再起動は不要
  です）。
- **"Plugin timed out" やプラグインのエラー** — プラグインがセッション
  のタイムアウト（既定120秒）を超えたか、異常終了しました。
  エントリの記録を見れば試行があったかどうかが分かります
  （`history` に `submit_attempted`（reaction／follow では
  `action_attempted`）があれば再送せず reconcile してください）。
  プラグインの標準エラーは `tabctl` を実行した端末に表示されます。
- **検索がチャレンジ／エラーで止まる** — サイトがチャレンジ画面を
  出しました。チャレンジ検知があるのは `asearch`、`msearch`、
  `ysearch` で、それらは突破せずに停止します。汎用の `search` には
  チャレンジ検知が無く、チャレンジ画面は通常の空結果や失敗として
  現れます。ログイン済みブラウザから時間を置いて再試行して
  ください。
- **note の dry-run で下書きが残った** — エディタの自動保存により、
  保存クリックを省いても下書きができることがあります。dry-run の
  後はサービスの下書き一覧を確認し、残っていれば削除してください。
- **ブラウザの窓が見当たらない／デスクトップの不調** — VNC 非常口で
  仮想デスクトップを直接見てください。コンテナを再起動すれば登録
  済みブラウザは全て復帰し、プロファイルと状態はホスト側にある
  ため失われません。

## 9. 安全上の注意

- CDP はログイン済みセッションを含むブラウザの完全な制御権です。
  公開ポートは loopback に閉じ、到達は SSH 経由に限定し、LAN や
  インターネットへ晒さないでください。
- ブラウザプロファイルにはセッション cookie が含まれます。実行時
  ディレクトリは git 管理外ですが、資格情報として扱ってください。
- 利用は人間の常識的なペースで、対象サイトの規約の範囲内で。
  レート制御と台帳は、それを既定の動作にするための仕組みです。
