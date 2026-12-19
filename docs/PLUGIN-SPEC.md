# gubernator — Plugin Specification

The contract between the gubernator core and site plugins: the wire
format, the RPC primitives a plugin may call, the site definition
format, and the plugin settings rules. The core-side guarantees these
build on (ledger, rate limits, gates) are in
[CORE-SPEC.md](CORE-SPEC.md); operating the system is covered by
[MANUAL.md](MANUAL.md).

> 日本語版は後半にあります。

## 1. Responsibility split

- **The core** owns the generic frame: the ledger, rate limits,
  account verification, origin pinning, the submit/action gates,
  confirmation extraction, and the plugin transport. A plugin never
  touches the ledger, the registry, or settings files directly.
- **A plugin** owns the site-specific procedure: which composer
  controls to click in which order, how to dismiss dialogs, when the
  site is ready. It works only through named *targets* — the keys of
  the site definition's `selectors` map — never through raw selectors
  of its own.
- A plugin cannot submit by itself *through the contract*: the actual
  submit click happens inside the core's gate when the plugin calls
  the `submit` primitive, and confirmation is always performed by the
  core against the live page, never asserted by the plugin.
- This boundary is a contract boundary, not an OS sandbox. A plugin
  is trusted local code running as an ordinary process under the same
  OS user; nothing technically prevents plugin code from reaching the
  browser or the network on its own. Plugins and site definitions are
  therefore operator-controlled local files, and the core's
  guarantees cover everything that goes through the RPC frame.

## 2. Process and wire format

### 2.1 Invocation

- The plugin named in the site definition's operation section
  (`plugin` key) is resolved inside the local plugin directory
  (`TABCTL_PLUGIN_DIR`, default `~/local`); it must be an existing
  `.py` file inside that directory.
- The core runs it as a separate process: `python3 -u <plugin>`, with
  stdin/stdout as the channel and stderr inherited (operator-visible).
  `TABCTL_PLUGIN_SETTINGS` is removed from the plugin's environment.

### 2.2 Framing

- JSON Lines: one JSON object per line, UTF-8, in both directions.
- Each line the plugin sends is at most 64 KiB (an unfinished line
  buffered beyond that is also an error). Lines from the core to the
  plugin (the initial job and responses) are not size-limited by the
  transport.
- A whole plugin session has a timeout (default 120 s); on expiry
  the core kills the process and the run fails. The deadline is
  enforced around transport I/O, so a plugin stuck inside one long
  primitive call is not interrupted until the call returns.
- The transport treats an abnormal exit code or a trailing partial
  line as an error and fails the run — unless confirmation had
  already matched, in which case the send flows may still record the
  entry as confirmed.

### 2.3 The initial job

The first line the plugin reads from stdin is the initial job:

| Key | Present for | Meaning |
| --- | --- | --- |
| `dry_run` | all | `true` when this run is a dry-run |
| `targets` | all | List of selector names available (the keys of the operation's `selectors` map) |
| `media_count` | post frame, note, listing | Number of attachments fixed in the draft (note always sends 0) |
| `operation` | all except `post` | The operation type name (`reply`, `quote`, `igpost`, `note`, `listing`, `reaction`, `follow`). The original `post` handshake omits it for compatibility |
| `desired` | reaction, follow | The wanted end state from the draft |
| `settings` | when a settings file exists | The extracted subset only: any of `login_method`, `credential_ref`, `flow` (§6) |

Notably absent: the post body, the reply/quote target, the account ID,
and any file path. The body reaches the page only through the core's
fill primitives (`fill`; for listing, `fill_field`); targets are
navigated and verified by the core from the ledger entry.

### 2.4 Requests and responses

- A request is `{"method": "<name>", "params": {...}}` (`params` may
  be omitted). The core answers `{"ok": true, "result": <value>}` or
  `{"ok": false, "error": "<message>"}`.
- A dispatch error does not by itself end the session: the plugin
  receives the error response and decides. Two exceptions — session
  expiry and settings refusal — propagate through the transport and
  abort the run instead. Of the two, only session expiry changes
  core state (global halt + ledger record); a settings refusal
  simply aborts the run.
- Primitive names and parameters are fixed per session type (§3).
  Unknown methods, and methods outside the session's contract, are
  refused with an error.

## 3. Primitive catalog

### 3.1 Common primitives (composer, note, and desired-state sessions)

| Method | Params | Result | Notes |
| --- | --- | --- | --- |
| `log` | `message` | `null` | Prints to the core's stderr. Never log input values (§7). |
| `signal` | `reason`: `warning` \| `locked` | halt record | The site is signalling a problem (a warning or lock interstitial). The core halts all posting immediately. Any other reason value halts with "unknown signal" and errors. |
| `query` | `target` | `{present, text}` | Visibility and text of a named target. |
| `wait_for` | `target`, `state` (default `visible`) | `null` | Waits for the named target to reach a Playwright state. |
| `screenshot` | — | path string | Saves a PNG of the current page under `exports/` and returns its path. |

Every primitive dispatch except `log`/`signal` first re-checks that
the page is still on the configured origin. The session-expiry check
(when configured) is evaluated at defined points — session open,
account verification, extraction — not on every primitive. The
listing frame differs on both counts: its `navigate` is handled
before the origin re-check (the destination is verified after
navigation), and its session-expiry check runs on every browser
dispatch (`log`/`signal` excluded).
The listing session supports only `log`, `signal`, and `screenshot`
from this set (see §3.5).

### 3.2 Composer frame (`post`, `reply`, `quote`, `igpost`)

| Method | Params | Result | Notes |
| --- | --- | --- | --- |
| `click` | `target` | `null` | Clicks a named target. Allowed targets are restricted per operation (below); a target that is, contains, or is contained by the submit control is refused — submitting is only possible via `submit`. |
| `fill` | — | `null` | Fills the `body` target with the ledger entry's body. Refused if the composer already holds text or unexpected attachments, and after submit. The plugin cannot supply the text. |
| `attach_file` | — | `null` | Sets the draft's files (fixed at draft time, hash-verified again here) on the `media` target. Refused after submit. |
| `submit` | — | `{dry_run: bool}` | Enters the core's submit gate (CORE-SPEC.md §3.4). In a dry-run it verifies composition and the submit control's enabled state without clicking, and returns `{dry_run: true}`. A second call after a successful submit is refused; the ledger gate records at most one real attempt per entry. |
| `finish_cleanup` | — | `null` | Dry-run only, after `submit`: acknowledges cleanup after discarding the composer; the core verifies that the composer body is no longer visible. A dry-run is not complete without it. |
| `extract_profile` | — | match or `null` | Post/quote/igpost confirmation: the core extracts the author's profile and matches the entry. Only after a real submit. |
| `extract_conversation` | — | match or `null` | Reply confirmation: like `extract_profile`, but on the target post's conversation page. |
| `navigate` | `target`: `home` | — | Post frame only: returns to the operation's `home_url`. Reply sessions stay on the target page and refuse `navigate`; quote sessions inherit the reply behaviour except that confirmation uses `extract_profile`. |

Click targets allowed per operation (the site definition must still
provide the selectors):

- `post`: `composer`, `close`, `discard` (+ `media` flows via
  `attach_file`)
- `reply`: same as post
- `quote`: `composer`, `quote_menu`, `close`, `discard`
- `igpost`: post's set plus `next` (advance the editor)

Required selectors in the site definition for this frame: `composer`,
`body`, `submit`, `close` always; `profile_link` for `post` and
`quote`; `next` for `igpost`; `quote_menu` for `quote`; `media` and
`media_ready` whenever the draft has attachments. Before the plugin
starts, the core calls `count()` on every configured selector once,
so a syntactically invalid selector fails early (a valid selector
that matches nothing is not caught here).

Operation notes:

- **reply / quote**: the core opens and verifies the target post
  (existence + author) before the plugin starts. The plugin begins on
  the target page.
- **igpost**: before sending, the core snapshots the post codes
  already on the profile grid and excludes them; afterwards the new
  post is identified by its new code and verified (URL, account path,
  timestamp, and caption when present), so confirmation also works
  without a caption.

### 3.3 Desired-state frame (`reaction`, `follow`)

| Method | Params | Result | Notes |
| --- | --- | --- | --- |
| `state` | — | `{state}` | Reads the current state via the state selectors (§5.4). |
| `apply` | — | `{dry_run, from_state}` | Enters the core's action gate and performs the toggle, returning the state before the change. If the current state already equals `desired`, `apply` fails with an error ("Already in the desired state") — read `state` first and skip `apply` when it already matches. In a dry-run no click happens. |
| `confirm_state` | — | `{resulting_state}` on success, `{state}` otherwise, `{dry_run: true}` in dry-runs | Re-reads the state for confirmation. May be called without a preceding `apply` (e.g. when the state already matched). |

Plus the common primitives of §3.1 (except that `click`/`fill`/
`attach_file`/`submit` are not part of this contract). If the state
already matches before the run reserves anything, the core completes
the entry as `already_satisfied` without starting the plugin's action
at all (CORE-SPEC.md §7) — on real sends only; in dry-runs the plugin
still runs, and the shipped examples skip `apply` and call
`confirm_state` when the state already matches.

### 3.4 Note frame (`note`)

| Method | Params | Result | Notes |
| --- | --- | --- | --- |
| `fill_title` | — | `null` | Fills the `title` target with the ledger entry's title. Refused if the editor already has a title. |
| `fill` | — | `null` | Fills the `body` target with the ledger entry's body. |
| `click` | `target` | `null` | As in §3.2, restricted to `composer`, `close`, `discard` (when configured), with the same submit-overlap protection. Used to open/close the editor and to discard. |
| `extract_draft` | — | reference or `null` | Confirmation: reads back the saved draft's edit URL (draft key) and title and matches them against the entry. |

`submit`, the common primitives, and `finish_cleanup` behave as in
§3.1–3.2. What `submit` clicks is whatever the site definition's
`submit` selector identifies: the definition must bind it to the
draft-save control only — the core cannot verify the control's
meaning, so that binding is the operator's responsibility when
writing a definition. Explicitly unavailable in this frame:
`navigate`, `extract_profile`, `attach_file` (a note draft has no
attachments and no publish step in the frame itself).

### 3.5 Listing frame (`listing`)

| Method | Params | Result | Notes |
| --- | --- | --- | --- |
| `navigate` | `target`: `sell` | — | Opens the site definition's `sell_url`. The only navigation target. |
| `fill_field` | `field`: `title` \| `description` \| `price` | `null` | Fills the field with the value from the ledger entry. The plugin cannot supply values. |
| `attach_file` | — | `null` | Attaches the draft's files (hash-verified) to the `media` target. |
| `verify_form` | — | `{ok, fields}` | Reads the form back and compares each field with the entry; the attached file count is compared only when the draft has attachments. The run only succeeds when `ok` is true. |
| `screenshot`, `log`, `signal` | | | As in §3.1. |

There is deliberately **no `submit` primitive** in this frame, and no
click primitive at all: no plugin behaviour can complete a listing.
The job's `dry_run` is always `true`.

### 3.6 Expected plugin workflow (composer frame)

1. Read the initial job. Check `job["operation"]` if the plugin is
   operation-specific.
2. Optionally probe for interstitials (`query` on signal targets) and
   `signal` out if the site is warning or locking.
3. Open the composer (`click` on `composer`; for quote, open the
   repost menu first — `click` on `quote_menu`). Fill and attach in
   the order the site requires: normally `wait_for` the `body`,
   `fill`, then `attach_file` if `media_count` > 0 and `wait_for`
   `media_ready`; igpost instead attaches first, advances the editor
   (`click` on `next`), and fills the caption last.
4. Call `submit`. If the result is `{dry_run: true}`, discard the
   composer (`click` `close`, `wait_for` `discard`, `click`
   `discard`) and call `finish_cleanup`.
5. Otherwise call the frame's confirmation primitive
   (`extract_profile` / `extract_conversation` for the composer
   frame, `extract_draft` for note).
6. Exit 0.

`local/example_post.py` is the minimal version of this;
`local/example_post_full.py` adds signal checks and waits.

## 4. What the core does around the plugin

For orientation, a `send` run is: resolve the site (exactly one
definition matching the account's service and the operation) → load
settings if any → open a fresh page on the profile's browser → open
home (post frame) or the verified target (reply/quote/action frames)
or the editor/sell page (note/listing) → validate the definition's
selectors → reserve (real sends only) → run the plugin → apply the
outcome to the ledger. When a session fails mid-run, the
post/action/note send flows try to capture a screenshot and append
its path to the error string; the capture itself can fail, and the
listing flow does not do this.

## 5. Site definition format

Site definitions live in `local/site_profiles.json`:
`{"profiles": [ <site>, ... ]}`. The file is local-only; the
repository ships `local/site_profiles.example.json` as the reference.
A site definition applies to a URL when its `match` string appears in
the URL (a substring match — write `match` values accordingly, e.g. a
full origin string), and for posting by its `account_check.service`
plus the operation sections it defines.

### 5.1 Top-level fields

| Field | Meaning |
| --- | --- |
| `service` | Service identifier. Read paths use it (with `account_check.service` preferred where present); write-path site resolution matches on `account_check.service`, not this field |
| `match` | String that must appear in the URL for this definition to apply (substring match) |
| `account_check` | `{service, js}` — see §5.2 |
| `item_selector`, `text_selector`, `author_selector`, `time_selector`, `id_link_selector` | Extraction: item container and its parts |
| `id_pattern` | Regex whose first capture group is the item ID. Extraction tries it against the URL path, then the full URL, and accepts numeric IDs; target parsing for replies/quotes applies it to the path |
| `slide` | Optional scroll-acquisition tuning: `scroll_target`, `scroll_ratio`, `end_selector`, `sticky_top` |
| `search` | Optional read-only search section: `url_template` (with `{q}`), `live_param`, `metrics` (name → selector string, or `{selector, label_pattern}`) |
| `session_checks` | Optional map of name → JavaScript for session-expiry checks (§5.3) |
| `post`, `reply`, `quote`, `igpost`, `note`, `listing`, `reaction`, `follow` | Per-operation sections (§5.4) |

### 5.2 `account_check`

`js` is a JavaScript expression evaluated in the page; it must return
the logged-in account's ID (string), or `null` when it cannot be
determined. The core compares it with the ledger entry's `account_id`.
The core polls the expression for up to 10 seconds, tolerating
transient nulls and evaluation errors while the page settles; a
mismatched ID, or no valid result within the window, is treated as
"cannot verify" and refuses posting (fail-closed). Keep the
expression read-only and side-effect free; it runs during session
open and inside the submit gate, and composer-frame confirmation
re-runs it (desired-state confirmation uses its own state checks;
note confirmation uses the draft's URL and title, except during
reconciliation, where opening the saved edit URL is followed by an
explicit account verification).

### 5.3 `session_checks`

A map from check names to JavaScript expressions returning truthy when
the session is expired (e.g. a login form is shown). A plugin settings
file references a check by name (`session.expired_check`); the core
evaluates it during account verification and extraction. Omitting the
reference is fine; a name that is supplied but not defined here
refuses the settings.

### 5.4 Operation sections

Each operation section has:

| Field | Meaning |
| --- | --- |
| `plugin` | Plugin filename inside the local plugin directory |
| `home_url` | The operation's home page; also pins the session origin (listing does not use `home_url`; its origin is pinned by `sell_url`) |
| `selectors` | Map of target name → CSS selector (Playwright syntax). Plugins only ever see the names |
| `target_url_template` | (reply/quote/reaction) Builds a target URL from `{author}` and `{id}` when a draft gives a bare ID |
| `profile_url_template` | (follow) Builds a profile URL from `{account}` |
| `sell_url` | (listing) The listing form's URL |
| `draft_url_pattern`, `edit_url_template` | (note) Recognise and rebuild a saved draft's edit URL |
| `confirmation_wait_seconds` | Optional polling budget for confirmation (default 10 in the posting session; the note session's implemented default is 15. Action and listing sessions do not use this setting) |

For `reaction` and `follow`, `selectors` are *state selectors*: the
keys are state names and each selector must match only when the target
is in that state — `liked` / `unliked` for reaction, `following` /
`not_following` for follow. The core reads the state as follows and
fails closed otherwise: for reaction, exactly one element may match
across the state selectors in total; for follow, exactly one button
may qualify, identified by its `aria-label` ending with the target
account, and the profile URL and the not-self rule are also
validated. A detection failure surfaces as an error — aborting the
run before the plugin starts, or returned to the plugin as an RPC
error during execution. `follow` may add a
`scope` selector restricting the search area and a `confirm` selector
for a confirmation dialog button. Required selector sets per operation
are listed in §3.2 (composer frame), §3.4 (note: `title`, `body`,
`submit`, `close`, `discard`), and §3.5 (listing: `title`,
`description`, `price`, plus `media` when attachments exist).

## 6. Plugin settings files

A plugin sometimes needs per-site, per-profile assistance data: which
login method an account uses, a reference name for an external
credential store, flow parameters, and which named check detects an
expired session.

- **Location**: `~/local/plugin_settings/<service>/<profile>.json`
  (the root is overridable with `TABCTL_PLUGIN_SETTINGS`). Local-only;
  the repository ships only `local/plugin_settings.example.json`.
- **Permissions**: no permissions for group or others on the
  directories and the file (typically `0700` / `0600`; stricter owner
  bits are accepted), owned by the operating user. The core verifies
  ownership and permissions from a directory-anchored file descriptor
  before reading, and refuses — without reading the contents — when
  they are looser.
- **Allowed keys**: `account_id` (required; must equal the registry's
  account ID for that service and profile — a mismatch stops the run
  as a file mix-up), `login_method` (a string, or `{type, provider}`),
  `credential_ref` (a non-empty string), `session` (`{expired_check}`
  only), `flow` (a flat map of scalar parameters). Exact duplicate
  keys are refused (normalisation is applied to the forbidden-key
  check, not to duplicate detection).
- **Forbidden keys**: a key is rejected, wherever it appears in the
  file and at any depth, when — after case-folding and replacing
  hyphens with underscores — the whole key is in the forbidden set
  (`password`, `token`, `api_key`, `secret`, `cookie`, `totp`,
  `seed`, `authorization`, `private_key`, …) or any of its
  underscore-separated components is. (Surrounding whitespace is
  stripped before these transformations.) This does not catch
  arbitrary compounds or camelCase names, so the rule stands on its
  own: never put credential values in a settings file, under any
  key name.
- **What the plugin receives**: only the extracted subset
  (`login_method`, `credential_ref`, `flow`) in the initial job.
  `account_id`, `session`, the file's SHA-256, and the file path never
  reach the plugin. The ledger records only that a settings file was
  used, with its service and SHA-256.
- **`credential_ref` is a name only.** gubernator has no mechanism
  that resolves it to a credential, and plugins must not treat it as
  one. Settings files must never contain credential values
  (passwords, tokens, cookies, 2FA seeds).

## 7. Rules for plugin authors

- Never write input you receive — settings values, post bodies, or
  anything passed by the core — to logs, standard error, or the
  screen. The settings *file* as a whole stays inside the core (the
  ledger records just the service and the SHA-256), but the extracted
  subset values do cross to the plugin by design; a plugin must not
  become the place where those received values leak into logs.
- Never open settings files (or any core-managed configuration)
  directly. Everything a plugin may use arrives through the core, in
  the initial job or as RPC results.
- Do not keep state between runs: each run is a fresh process with a
  fresh page. Anything that must persist belongs in the ledger, via
  the core.
- Treat every RPC error as possibly transient page state: re-check
  with `query` / `wait_for` rather than assuming. But never retry
  `submit` — the core allows exactly one attempt per entry.
- If the site shows a warning or lock interstitial, use `signal`
  instead of trying to work around it. The core records a global
  halt that blocks further sends at the gates; that is the intended
  outcome.

## 8. Adding a new operation type

Operation types are core features, not plugins. Adding one means, in
the core: registering the operation name in the ledger module
(drafts refuse operation types that have no rate-limit defaults, so
add those to `config/rate_limits.json` in the same change); defining
its submission-identity key (what makes two drafts "the same
submission"); a CLI subcommand set (`draft` / `send` / `status` /
`reconcile` / `halt` / `resume` / `limits`) following the existing
frame; a session class implementing the frame's `dispatch`; the
operation section in the site definition format; an example plugin;
and tests. New operation types start under a mandatory dry-run period
(CORE-SPEC.md §6).

## 9. Examples shipped in this repository

| File | Shows |
| --- | --- |
| `local/example_post.py` | Minimal post plugin (modal composer) |
| `local/example_post_full.py` | Post plugin with signal checks and waits |
| `local/example_reply.py` | Reply plugin (`extract_conversation` confirmation) |
| `local/example_quote.py` | Quote plugin |
| `local/example_reaction.py` | Reaction (desired-state) plugin |
| `local/example_follow.py` | Follow (desired-state) plugin |
| `local/example_igpost.py` | Photo-post plugin |
| `local/example_note_draft.py` | Note draft plugin |
| `local/example_listing.py` | Listing plugin (no submit path) |
| `local/site_profiles.example.json` | Reference site definition covering all section types (URL templates are illustrative; adapt them to the real site) |
| `local/plugin_settings.example.json` | Reference settings file |

---

# プラグイン仕様書（日本語）

gubernator コアとサイトプラグインの間の契約（通信形式、プラグインが
呼べる RPC プリミティブ、サイト定義の形式、プラグイン設定の規則）を
記述します。これらが前提とするコア側の保証（台帳、レート制御、
ゲート）は [CORE-SPEC.md](CORE-SPEC.md)、システムの運用は
[MANUAL.md](MANUAL.md) を参照してください。

## 1. 責務の境界

- **コア**が持つのは汎用の枠組みです。台帳、レート制御、アカウント
  照合、origin の固定、送信／アクションのゲート、完了確認の抽出、
  プラグイン輸送。プラグインが台帳、登録表、設定ファイルに直接
  触れることはありません。
- **プラグイン**が持つのはサイト固有の手順です。コンポーザのどの
  コントロールをどの順で押すか、ダイアログをどう閉じるか、サイトが
  準備できたのはいつか。プラグインが扱えるのは名前付きの*対象*
  （サイト定義の `selectors` のキー）だけで、自分で書いたセレクタは
  使えません。
- プラグインだけでは、*契約を通じては*送信できません。実際の送信
  クリックは、プラグインが `submit` プリミティブを呼んだときにコア
  のゲートの中で起き、完了確認は常にコアが実ページに対して行い
  ます。プラグインが「送信できた」と主張する経路はありません。
- この境界は契約上の境界であって、OS のサンドボックスではありま
  せん。プラグインは信頼されたローカルコードで、同じ OS ユーザーの
  通常プロセスとして動きます。プラグインのコードが自力でブラウザや
  ネットワークへ到達することを技術的に防ぐものはありません。
  したがってプラグインとサイト定義は運用者が管理するローカル
  ファイルであり、コアの保証は RPC の枠組みを通るもの全てに
  適用されます。

## 2. プロセスと通信形式

### 2.1 起動

- サイト定義の操作節で指定されたプラグイン（`plugin` キー）は、
  ローカルのプラグインディレクトリ（`TABCTL_PLUGIN_DIR`、既定は
  `~/local`）の中で解決されます。そのディレクトリ内に実在する
  `.py` ファイルでなければなりません。
- コアは別プロセスとして `python3 -u <plugin>` で起動し、標準入出力
  が通信路、標準エラーは継承されます（運用者に見えます）。
  プラグインの環境からは `TABCTL_PLUGIN_SETTINGS` が取り除かれます。

### 2.2 フレーミング

- JSON Lines：双方向とも、1行に1つの JSON オブジェクト（UTF-8）。
- プラグインが送る行は最大64 KiB（未完のままバッファがそれを超える
  場合もエラーです）。コアからプラグインへの行（初期ジョブと
  レスポンス）に輸送側のサイズ制限はありません。
- セッション全体にはタイムアウト（既定120秒）があり、超過したら
  コアがプロセスを終了し、その実行は失敗します。期限は輸送の
  入出力の周りで強制されるため、1つの長いプリミティブ呼び出しの
  中で止まっているプラグインは、その呼び出しが戻るまで割り込まれ
  ません。
- 輸送は、異常な終了コードや末尾の未完の行をエラーとして実行を
  失敗させます。ただし完了確認が既に一致していた場合は、送信
  フロー側でそのエントリを確定として記録することがあります。

### 2.3 初期ジョブ

プラグインが標準入力から最初に読む1行が初期ジョブです。

| キー | 対象 | 意味 |
| --- | --- | --- |
| `dry_run` | 全て | この実行がドライランかどうか |
| `targets` | 全て | 利用できるセレクタ名の一覧（操作節の `selectors` のキー） |
| `media_count` | post 系、note、listing | 下書きで確定した添付の件数（note は常に0） |
| `operation` | `post` 以外の全て | 操作種別の名前（`reply`、`quote`、`igpost`、`note`、`listing`、`reaction`、`follow`）。元の `post` の握手は互換のためこのキーを付けません |
| `desired` | reaction、follow | 下書きで宣言した望む最終状態 |
| `settings` | 設定ファイルがある場合 | 抽出済みの部分集合のみ：`login_method`、`credential_ref`、`flow` のいずれか（§6） |

注目すべき不在：投稿本文、reply／quote の対象、アカウント ID、
ファイルパスは渡りません。本文がページに届くのはコアの fill 系
プリミティブ（`fill`。listing では `fill_field`）経由だけで、
対象への遷移と確認はコアが台帳エントリから行います。

### 2.4 リクエストとレスポンス

- リクエストは `{"method": "<名前>", "params": {...}}`（`params` は
  省略可）。コアは `{"ok": true, "result": <値>}` か
  `{"ok": false, "error": "<メッセージ>"}` で答えます。
- 処理中のエラーは、それだけではセッションを終わらせません。
  エラーレスポンスを受けて判断するのはプラグインです。例外は
  セッション切れと設定拒否の2つで、輸送を素通りして実行を中断
  します。この2つのうち、コアの状態を変える（全停止＋台帳記録）
  のはセッション切れだけで、設定拒否は実行を中断するだけです。
- プリミティブの名前と引数はセッション種別ごとに固定です（§3）。
  未知のメソッドや、そのセッションの契約外のメソッドはエラーで
  拒否されます。

## 3. プリミティブ一覧

### 3.1 共通プリミティブ（コンポーザ系、note 系、desired state 系）

| メソッド | 引数 | 結果 | 備考 |
| --- | --- | --- | --- |
| `log` | `message` | `null` | コアの標準エラーへ出力。受け取った値を記録してはいけません（§7） |
| `signal` | `reason`：`warning` \| `locked` | 停止の記録 | サイトが問題（警告やロックの割り込み画面）を示している。コアは投稿を即座に全停止します。それ以外の理由値は「未知のシグナル」として停止＋エラーになります |
| `query` | `target` | `{present, text}` | 名前付き対象の可視性とテキスト |
| `wait_for` | `target`、`state`（既定 `visible`） | `null` | 名前付き対象が Playwright の状態に到達するまで待つ |
| `screenshot` | — | パスの文字列 | 現在のページの PNG を `exports/` に保存し、そのパスを返す |

`log`／`signal` 以外の全プリミティブは、処理前にページが設定済み
origin を離れていないことを再確認します。セッション切れ判定は
（設定されていれば）定められた地点（セッション開始、アカウント
照合、抽出）で評価され、全てのプリミティブで毎回評価されるわけ
ではありません。listing の枠組みはこの2点が異なります。`navigate`
は origin の再確認より前に処理され（遷移先は遷移後に検証される）、
セッション切れ判定は `log`／`signal` を除くブラウザ系の全ての
dispatch で実行されます。listing
セッションでは、この集合のうち `log`、`signal`、`screenshot`
だけが使えます（§3.5 参照）。

### 3.2 コンポーザ系（`post`、`reply`、`quote`、`igpost`）

| メソッド | 引数 | 結果 | 備考 |
| --- | --- | --- | --- |
| `click` | `target` | `null` | 名前付き対象をクリック。許可される対象は操作ごとに制限され（下記）、送信コントロール自体・それを含む対象・それに含まれる対象は拒否されます。送信は `submit` 経由でのみ可能です |
| `fill` | — | `null` | `body` 対象に台帳エントリの本文を入力。コンポーザに既に本文や想定外の添付がある場合と、送信後は拒否。プラグインが本文を指定することはできません |
| `attach_file` | — | `null` | 下書きのファイル（下書き時に確定し、ここで再度ハッシュ検証）を `media` 対象に設定。送信後は拒否 |
| `submit` | — | `{dry_run: bool}` | コアの送信ゲートに入ります（CORE-SPEC.md §3.4）。ドライランでは構成と送信コントロールの有効性を確認するだけでクリックせず、`{dry_run: true}` を返します。送信成功後の2回目の呼び出しは拒否され、台帳のゲートが記録する実試行はエントリごとに最大1回です |
| `finish_cleanup` | — | `null` | ドライラン専用、`submit` の後。コンポーザを破棄したうえでのクリーンアップの通知。コアはコンポーザの本文が非表示になったことを確認します。これが無いとドライランは完了になりません |
| `extract_profile` | — | 照合結果または `null` | post／quote／igpost の完了確認。コアが著者のプロフィールを抽出してエントリと照合します。実送信の後にのみ呼べます |
| `extract_conversation` | — | 照合結果または `null` | reply の完了確認。`extract_profile` と同じことを対象ポストの会話ページで行います |
| `navigate` | `target`：`home` | — | post 系のみ。操作の `home_url` へ戻ります。reply セッションは対象ページに留まり `navigate` を拒否します。quote セッションは reply の挙動を継承しますが、完了確認は `extract_profile` を使います |

操作ごとに許可されるクリック対象（サイト定義側にセレクタの用意は
必要です）：

- `post`：`composer`、`close`、`discard`（メディアは `attach_file` 経由）
- `reply`：post と同じ
- `quote`：`composer`、`quote_menu`、`close`、`discard`
- `igpost`：post の組に `next`（エディタを進める）を追加

この枠組みでサイト定義に必須のセレクタ：常に `composer`、`body`、
`submit`、`close`。`post` と `quote` では `profile_link`、`igpost`
では `next`、`quote` では `quote_menu`、下書きに添付がある場合は
`media` と `media_ready`。プラグインが始まる前に、コアは設定済み
セレクタについて全て一度 `count()` を呼び出すため、構文の不正な
セレクタは早い段階で失敗します（構文は正しいが何にも一致しない
セレクタは、ここでは捕捉されません）。

操作固有の注意：

- **reply／quote**：プラグインが始まる前に、コアが対象ポストを開いて
  （実在と著者を）確認します。プラグインは対象ページから始まります。
- **igpost**：送信の前に、コアはプロフィールのグリッドに既にある
  投稿コードを控えて除外対象とし、送信後に新しいコードで新規
  投稿を特定して（URL、アカウントパス、時刻、キャプションが
  あればキャプションを）検証します。そのためキャプション無し
  でも確定できます。

### 3.3 desired state 系（`reaction`、`follow`）

| メソッド | 引数 | 結果 | 備考 |
| --- | --- | --- | --- |
| `state` | — | `{state}` | 状態セレクタで現在の状態を読む（§5.4） |
| `apply` | — | `{dry_run, from_state}` | コアのアクションゲートに入って切り替えを実行し、変更前の状態を返します。現在の状態が既に `desired` と一致している場合、`apply` はエラー（"Already in the desired state"）で失敗します。先に `state` を読み、既に一致していれば `apply` を省略してください。ドライランではクリックは起きません |
| `confirm_state` | — | 成功時は `{resulting_state}`、それ以外は `{state}`、ドライランでは `{dry_run: true}` | 状態を再読み取りして確認します。`apply` の前でも呼べます（状態が既に一致していた場合など） |

加えて §3.1 の共通プリミティブが使えます（`click`／`fill`／
`attach_file`／`submit` はこの契約に含まれません）。実行が何かを
確保する前に状態が既に一致していれば、コアはプラグインの操作を
始めることなく、そのエントリを `already_satisfied` として完了
させます（CORE-SPEC.md §7）。これは実送信の場合だけで、ドライラン
ではプラグインは通常どおり動き、同梱サンプルは状態が既に一致して
いるときは `apply` を省略して `confirm_state` を呼びます。

### 3.4 note 系（`note`）

| メソッド | 引数 | 結果 | 備考 |
| --- | --- | --- | --- |
| `fill_title` | — | `null` | `title` 対象に台帳エントリのタイトルを入力。エディタに既にタイトルがある場合は拒否 |
| `fill` | — | `null` | `body` 対象に台帳エントリの本文を入力 |
| `click` | `target` | `null` | §3.2 と同じですが、対象は `composer`、`close`、`discard` に制限され、送信との重なり保護も同じです。エディタの開閉と破棄に使います |
| `extract_draft` | — | 参照または `null` | 完了確認。保存された下書きの編集 URL（下書きキー）とタイトルを読み戻してエントリと照合する |

`submit`、共通プリミティブ、`finish_cleanup` の挙動は §3.1〜3.2 と
同じです。`submit` がクリックするのは、サイト定義の `submit`
セレクタが指すものです。定義がそれを下書き保存のコントロールだけ
に結び付けることが必要で、コアはそのコントロールの意味を検証
できません。そのため、結び付けは定義を書く運用者の責任です。
この枠組みで明示的に使えないもの：`navigate`、`extract_profile`、
`attach_file`（note の下書きに添付は無く、この枠組み自体に公開の
工程もありません）。

### 3.5 listing 系（`listing`）

| メソッド | 引数 | 結果 | 備考 |
| --- | --- | --- | --- |
| `navigate` | `target`：`sell` | — | サイト定義の `sell_url` を開く。唯一の遷移対象 |
| `fill_field` | `field`：`title` \| `description` \| `price` | `null` | 台帳エントリの値でフィールドを入力。プラグインが値を指定することはできません |
| `attach_file` | — | `null` | 下書きのファイル（ハッシュ検証済み）を `media` 対象に添付 |
| `verify_form` | — | `{ok, fields}` | フォームを読み戻し、各フィールドをエントリと比べる。添付ファイル数の照合は、下書きに添付がある場合のみ行う。実行が成功するのは `ok` が真のときだけ |
| `screenshot`、`log`、`signal` | | | §3.1 と同じ |

この枠組みには意図的に **`submit` プリミティブが無く**、クリックの
プリミティブもありません。いかなるプラグインの挙動でも出品を確定
させることはできません。ジョブの `dry_run` は常に `true` です。

### 3.6 プラグインの標準的な流れ（コンポーザ系）

1. 初期ジョブを読む。操作専用プラグインなら `job["operation"]` を確認する。
2. 必要なら割り込み画面を調べ（シグナル対象への `query`）、サイトが警告やロックを示していれば `signal` する。
3. コンポーザを開く（`composer` を `click`。quote では先に再投稿メニューを開くため `quote_menu` を `click`）。入力と添付はサイトが要求する順序で行う。通常は `body` を `wait_for` し、`fill`、`media_count` > 0 なら `attach_file`、`media_ready` を `wait_for` する。igpost は逆に、先に添付し、エディタを進め（`next` を `click`）、キャプション入力を最後に行う。
4. `submit` を呼ぶ。結果が `{dry_run: true}` なら、コンポーザを破棄し（`close` を `click`、`discard` を `wait_for`、`discard` を `click`）、`finish_cleanup` を呼ぶ。
5. それ以外なら、その枠組みの完了確認プリミティブ（コンポーザ系は `extract_profile`／`extract_conversation`、note は `extract_draft`）を呼ぶ。
6. 終了コード0で終わる。

`local/example_post.py` がこの最小形で、`local/example_post_full.py`
はシグナル確認と待機を足した版です。

## 4. コアがプラグインの周りで行うこと

参考として、`send` の実行は次の順序です。サイトの解決（アカウントの
サービスと操作に一致する定義がちょうど1つ）→ 設定があれば読み込み
→ プロファイルのブラウザに新しいページを開く → ホーム（post 系）、
確認済みの対象（reply／quote／action 系）、エディタ／出品ページ
（note／listing）を開く → 定義のセレクタを検証 → 確保（実送信のみ）
→ プラグインの実行 → 結果を台帳へ反映。セッションが途中で失敗した
場合、post／action／note の送信フローはスクリーンショットの取得を
試みて、そのパスをエラー文字列に付けます。取得自体が失敗すること
もあり、listing のフローにはこの処理はありません。

## 5. サイト定義の形式

サイト定義は `local/site_profiles.json` に置きます。形式は
`{"profiles": [ <サイト>, ... ]}` です。ファイルはローカル専用で、
リポジトリには参照用の `local/site_profiles.example.json` が入って
います。サイト定義は、その `match` 文字列が URL に含まれるときに
適用され（部分文字列の包含です。`match` の値はその前提で書いて
ください。例：origin 全体の文字列）、投稿では
`account_check.service` と定義済みの操作節で選ばれます。

### 5.1 トップレベルの項目

| 項目 | 意味 |
| --- | --- |
| `service` | サービス識別子。読み取り系ではこの値が使われ（`account_check.service` がある場合はそちらが優先）、書き込み系のサイト解決はこの項目ではなく `account_check.service` で照合する |
| `match` | この定義が適用されるために URL に含まれていなければならない文字列（部分文字列の包含） |
| `account_check` | `{service, js}` — §5.2 |
| `item_selector`、`text_selector`、`author_selector`、`time_selector`、`id_link_selector` | 抽出用：アイテムのコンテナとその部品 |
| `id_pattern` | 最初のキャプチャ群がアイテム ID になる正規表現。抽出では URL のパス、次に URL 全体に対して試し、数値の ID のみ受理する。reply／quote の対象解析ではパスに対して適用する |
| `slide` | 任意。スクロール取得の調整：`scroll_target`、`scroll_ratio`、`end_selector`、`sticky_top` |
| `search` | 任意。読み取り専用検索の節：`url_template`（`{q}` を含む）、`live_param`、`metrics`（名前→セレクタ文字列、または `{selector, label_pattern}`） |
| `session_checks` | 任意。セッション切れ判定の名前→JavaScript の対応（§5.3） |
| `post`、`reply`、`quote`、`igpost`、`note`、`listing`、`reaction`、`follow` | 操作ごとの節（§5.4） |

### 5.2 `account_check`

`js` はページ内で評価される JavaScript の式で、ログイン中アカウント
の ID（文字列）を返す必要があります。判定できない場合は `null` を
返します。コアは結果を台帳エントリの `account_id` と比べます。
コアはこの式を最大10秒間ポーリングし、ページの描画待ちの間の一時
的な null や評価エラーは許容します。アカウント ID の不一致、または
窓の内に有効な結果が得られなければ「確認できない」として扱い、
投稿を拒否します（フェイルクローズド）。式は読み取り専用で副作用
の無いものにしてください。セッション開始時と送信ゲート内で実行
され、コンポーザ系の完了確認でも再度実行されます（desired state
系の確認は独自の状態確認を使い、note の確認は下書きの URL と
タイトルを使います。ただし reconcile の場合は例外で、保存済み
編集 URL を開いた後に明示的なアカウント照合を行います）。

### 5.3 `session_checks`

名前→JavaScript 式の対応で、式はセッションが切れている（ログイン
フォームが表示されている等）ときに真を返します。プラグイン設定
ファイルが名前で参照し（`session.expired_check`）、コアはアカウント
照合と抽出の過程で評価します。参照を省略するのは構いませんが、
指定した名前がここに定義されていなければ設定自体を拒否します。

### 5.4 操作節

各操作節の項目：

| 項目 | 意味 |
| --- | --- |
| `plugin` | ローカルのプラグインディレクトリ内のプラグインファイル名 |
| `home_url` | その操作のホームページ。セッションの origin の固定にも使う（listing は `home_url` を使わず、origin は `sell_url` で固定される） |
| `selectors` | 対象名→CSS セレクタ（Playwright の構文）の対応。プラグインに見えるのは名前だけ |
| `target_url_template` | （reply／quote／reaction）下書きが素の ID を渡した場合に `{author}` と `{id}` から対象 URL を組み立てる |
| `profile_url_template` | （follow）`{account}` からプロフィール URL を組み立てる |
| `sell_url` | （listing）出品フォームの URL |
| `draft_url_pattern`、`edit_url_template` | （note）保存された下書きの編集 URL の認識と再構成 |
| `confirmation_wait_seconds` | 任意。完了確認のポーリング予算（posting セッションの既定は10。note セッションの実装上の既定は15。action セッションと listing セッションでは使われない） |

`reaction` と `follow` では、`selectors` は*状態セレクタ*です。
キーが状態名で、各セレクタは対象がその状態にあるときにだけ一致し
なければなりません。reaction は `liked`／`unliked`、follow は
`following`／`not_following` です。コアの状態の読み方は次のとおり
で、それ以外はフェイルクローズドで止めます。reaction では、状態
セレクタ全体で一致する要素がちょうど1つだけであること。follow
では、`aria-label` が対象アカウントで終わるボタンがちょうど1つ
だけ該当すること（プロフィール URL と自分自身でないことの検証も
行います）。判定の失敗はエラーとして現れます。プラグイン開始前
では実行が中断され、実行中では RPC エラーとしてプラグインへ
返ります。`follow` では、探索範囲を絞る `scope`
セレクタと、確認ダイアログのボタン用の `confirm` セレクタを追加
できます。操作ごとの必須セレクタは §3.2（コンポーザ系）、§3.4
（note：`title`、`body`、`submit`、`close`、`discard`）、§3.5
（listing：`title`、`description`、`price`、添付がある場合は
`media`）に挙げたとおりです。

## 6. プラグイン設定ファイル

プラグインがサイト・プロファイルごとの補助情報を必要とする場合が
あります。ログイン方式の種別、外部の資格情報ストアへの参照名、
フローのパラメータ、セッション切れ判定の名前です。

- **置き場所**：`~/local/plugin_settings/<サービス>/<プロファイル>.json`
  （ルートは `TABCTL_PLUGIN_SETTINGS` で差し替え可能）。ローカル
  専用で、リポジトリには `local/plugin_settings.example.json` のみが
  入ります。
- **パーミッション**：ディレクトリとファイルにグループ／他者の
  パーミッションが無いこと（典型的には `0700`／`0600`。所有者
  ビットがより厳しい場合も通ります）、所有者は運用ユーザー本人。
  コアは、ディレクトリに固定したファイルディスクリプタ経由で
  所有者とパーミッションを検証してから読み、緩い場合は**内容を
  読まずに**拒否します。
- **許可されるキー**：`account_id`（必須。そのサービス・プロファイル
  に対する登録表のアカウント ID と一致しなければならず、不一致は
  ファイルの取り違えとして実行を止める）、`login_method`（文字列、
  または `{type, provider}`）、`credential_ref`（空でない文字列）、
  `session`（`{expired_check}` のみ）、`flow`（スカラー値の平坦な
  対応）。完全一致の重複キーは拒否されます（正規化が適用される
  のは禁止キーの判定で、重複の検出ではありません）。
- **禁止されるキー**：キーは、ファイル内のどこに現れても（深さに
  よらず）、次の条件で拒否されます。小文字化とハイフンの
  アンダースコア化を行ったうえで、キー全体が禁止集合
  （`password`、`token`、`api_key`、`secret`、`cookie`、`totp`、
  `seed`、`authorization`、`private_key` など）に含まれる場合、
  またはアンダースコアで区切った構成要素のいずれかが禁止集合に
  含まれる場合です。（これらの変換の前に、前後の空白が取り除か
  れます。）任意の複合名や camelCase の名前はこれでは捕捉され
  ません。したがって原則は独立に成り立ちます。資格情報の値は、
  どんなキー名でも設定ファイルに入れてはいけません。
- **プラグインへ渡るもの**：初期ジョブで渡されるのは抽出済みの部分
  集合（`login_method`、`credential_ref`、`flow`）だけです。
  `account_id`、`session`、ファイルの SHA-256、ファイルパスは
  プラグインに届きません。台帳には、設定ファイルを使ったという
  事実と、そのサービス名と SHA-256 だけが記録されます。
- **`credential_ref` は参照名だけです。** gubernator にはそれを資格
  情報の実体へ解決する仕組みは無く、プラグインも実体として扱っては
  いけません。設定ファイルに資格情報の値（パスワード、トークン、
  cookie、2要素認証の種）を入れてはいけません。

## 7. プラグイン作成時の制約

- コアから受け取った入力（設定値、投稿本文、その他コア経由で渡された
  値）を、ログ・標準エラー・画面へ出力してはいけません。設定
  ファイル*全体*はコアの内側だけに存在しますが（台帳に記録される
  のはサービス名と SHA-256 だけです）、抽出された部分集合の値は
  設計としてプラグインへ渡ります。受け取った値がプラグイン側の
  ログへ漏れる場所になってはいけません。
- 設定ファイル（およびコアが管理する設定）を直接開いてはいけません。
  プラグインが使ってよいものは、初期ジョブと RPC の結果としてコア
  から渡されたものだけです。
- 実行をまたいで状態を持たないでください。実行のたびに新しい
  プロセスと新しいページです。永続化すべきものは、コア経由で台帳に
  入るものです。
- RPC のエラーは一時的なページ状態の可能性があります。決め打ち
  せず、`query`／`wait_for` で確かめてください。ただし `submit` の
  再試行は決してしないでください。コアが許可する試行はエントリ
  ごとに1回だけです。
- サイトが警告やロックの割り込み画面を示したら、回避しようとせず
  `signal` を使ってください。コアは全停止を記録し、以後の送信は
  ゲートで止まります。それが意図した結果です。

## 8. 新しい操作種別の追加

操作種別はプラグインではなくコアの機能です。追加するにはコア側で：
台帳モジュールへの操作名の登録（レート枠の既定値が無い操作種別は
下書き自体が拒否されるため、`config/rate_limits.json` への追加を
同じ変更に含めること）、送信の同一性キーの定義（どの下書き同士が
「同じ送信」になるか）、既存の枠組みに沿った CLI サブコマンド一式
（`draft`／`send`／`status`／`reconcile`／`halt`／`resume`／
`limits`）、その枠組みの `dispatch` を実装するセッションクラス、
サイト定義形式への操作節の追加、サンプルプラグイン、テストが
必要です。新しい操作種別は dry-run 必須期間から始まります
（CORE-SPEC.md §6）。

## 9. リポジトリ同梱のサンプル

| ファイル | 内容 |
| --- | --- |
| `local/example_post.py` | 最小の投稿プラグイン（モーダル型コンポーザ） |
| `local/example_post_full.py` | シグナル確認と待機を備えた投稿プラグイン |
| `local/example_reply.py` | reply プラグイン（`extract_conversation` で確認） |
| `local/example_quote.py` | quote プラグイン |
| `local/example_reaction.py` | reaction（desired state）プラグイン |
| `local/example_follow.py` | follow（desired state）プラグイン |
| `local/example_igpost.py` | 写真投稿プラグイン |
| `local/example_note_draft.py` | note 下書きプラグイン |
| `local/example_listing.py` | listing プラグイン（送信経路なし） |
| `local/site_profiles.example.json` | 全ての節の種類を網羅した参照用サイト定義（URL テンプレートは例示で、実サイトに合わせて適応すること） |
| `local/plugin_settings.example.json` | 参照用の設定ファイル |
