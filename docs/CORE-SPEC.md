# gubernator — Core Specification

This document states the contracts the gubernator core keeps for every
write operation, regardless of site or plugin: the posting ledger, rate
limiting, account verification, dry-run behaviour, session-expiry
handling, and the plugin isolation boundary. It describes the behaviour
of the current implementation; the user-facing guide is
[MANUAL.md](MANUAL.md), and the contract for plugin authors is
[PLUGIN-SPEC.md](PLUGIN-SPEC.md).

> 日本語版は後半にあります。

## 1. Scope and layering

- The core owns: profile registry validation, the posting ledger, rate
  limiting, account verification, the submit gate, reconciliation, and
  the plugin transport.
- Site-specific knowledge (selectors, ID rules, composer layouts) lives
  in site definitions and plugins, outside the core. A small number of
  service-shaped matching helpers (permalink and post-URL conventions
  used during confirmation) live in the session code.
- Within the core, there is no code path that submits content without
  going through the ledger and the gates described here. A plugin
  acting through the RPC primitives in PLUGIN-SPEC.md can only *ask*
  the core to act. Plugins are trusted local code, however: they run
  as ordinary processes under the same OS user, and the isolation in
  §9 is process separation plus a contract, not an OS-level sandbox.

## 2. Operation types

All write operations share one frame. The current operation types are:

| Operation | Meaning | Confirmation source |
| --- | --- | --- |
| `post` | New post (text and/or up to 4 attachments) | Author's profile feed |
| `reply` | Reply to a specific target post | The target's conversation page |
| `quote` | Quote of a specific target post (no media yet) | Author's profile feed |
| `igpost` | Photo post (media required; caption optional) | Profile grid + the new post's page |
| `note` | Save an article draft (title + body file); no publish path | The saved draft's edit URL + title read-back |
| `listing` | Prepare a marketplace listing form; **no submit primitive exists** | Form read-back verification |
| `reaction` | Desired-state: like / unlike a target post | State selectors on the target |
| `follow` | Desired-state: follow / unfollow an account | State selectors on the target profile |

Read-only commands (`extract`, `search`, `asearch` / `adetail`,
`msearch` / `ysearch`) never touch the ledger or the rate limits.

## 3. The posting ledger

### 3.1 Storage

- The ledger is an append-only JSON Lines file (`posts.jsonl`) in the
  state directory (`TABCTL_STATE_DIR`, default `~/state` inside the
  container). Each state change appends a full snapshot of the entry;
  readers take the last line per entry ID. Every append is flushed and
  fsynced.
- Access is serialised with an flock-protected lock; a separate
  per-profile operation lock serialises a whole send/reconcile run for
  one profile.
- An entry carries: `id` (UUID), `profile`, `service`, `account_id`,
  `body`, `body_hash`, `media` (file names), `media_hashes`,
  `operation`, `planned_at`, `submitted_at`, `confirmed_at`,
  `status_id`, `status_url`, and a `history` list of
  `{state, at, note}` records. Operation-specific fields: `title`
  (note), `listing_title` / `listing_price` (listing),
  `reply_to_id` / `reply_to_url` / `reply_to_author` (reply),
  `quote_of_id` / `quote_of_url` / `quote_of_author` (quote),
  `target_id` / `target_url` / `target_author` or `target_account`
  (reaction / follow), and `desired` (reaction / follow).
- Draft bodies and titles are stored in the ledger by design — the
  ledger is the record of what was sent. Plugin settings contents are
  never stored: when a settings file was used, the ledger records only
  the service name and the file's SHA-256 (note `settings_used`).
  Error strings from failed runs are recorded as they occurred.

### 3.2 Body identity and attachments

- `body_hash` is the SHA-256 of the whitespace-normalised body
  (all runs of whitespace collapsed to single spaces). Confirmation
  matching compares hashes, so reflowed whitespace does not break it.
- Attachments live under the post-media root (`TABCTL_POST_MEDIA`,
  default `~/post_media`). A draft may name at most 4 files, by
  relative path inside that root only. Their SHA-256 hashes are
  recorded at draft time and re-verified at send time and again when
  the plugin attaches them; a changed file refuses the send.

### 3.3 States and transitions

States: `planned`, `unknown`, `confirmed`, `needs_human`, `failed`.
The core enforces this transition table; anything else is rejected:

| From | To | When |
| --- | --- | --- |
| planned | planned | Dry-run finished or failed (notes `dry_run`, `dry_run_failed`); settings/session notes |
| planned | failed | A non-dry-run send failed before any submit attempt |
| planned | confirmed | Only for `reaction` / `follow` with note `already_satisfied` (see §7) |
| planned | unknown | Reservation (note `reserved`; `submitted_at` is stamped) |
| unknown | unknown | Attempt records, `confirmation_pending`, `settings_used` |
| unknown | confirmed | Confirmation matched, during send or reconcile |
| unknown | needs_human | Reconcile found no match; target unavailable; session expired; empty body prevents automatic confirmation |
| unknown | failed | Failure before any submit attempt was recorded |

`confirmed`, `needs_human`, and `failed` are terminal in the table: the
core offers no transition out of them. The "When" column describes the
flows that produce each transition; what the core enforces is the
source and destination states, plus the explicitly noted special cases
(the `already_satisfied` shortcut, and the ban on failing an attempted
entry) — not the note text.

### 3.4 The send sequence

1. **Draft** — `draft` validates the operation, the target fields, and
   that the profile registry holds an expected account for the
   service; it appends a `planned` entry (note `draft`). An operation
   type with no configured rate limits cannot be drafted.
2. **Start checks** — the entry must be `planned`; posting must not be
   halted; and no other `unknown` entry for the same profile may share
   the same *submission key* (operation + body hash, plus the target ID
   for reply/quote; target + desired state for reaction/follow). For a
   real (non-dry-run) send, rate capacity is also checked here.
3. **Reserve** — a real send moves the entry to `unknown` with note
   `reserved` and stamps `submitted_at`. This is the moment the entry
   starts counting against the rate limits (§4).
4. **Submit gate** — the plugin's `submit` primitive enters the core's
   submit gate. Inside the gate, in order: the halt flag is re-checked;
   the entry must be a reserved `unknown`; no earlier attempt may
   exist; the verification callback runs (account verification plus,
   for composer operations, a check that the composer text equals the
   draft body); the attempt is recorded in the ledger
   (`submit_attempted` / `action_attempted`); only then does the core
   perform the click. Recording the attempt *before* the click is
   deliberate: a crash mid-click leaves the entry `unknown`, never
   silently re-sendable.
5. **Confirmation** — after the click, the core extracts the live page
   (profile feed, target conversation, or operation-specific source)
   and matches (§3.5). A match moves the entry to `confirmed` with the
   found `status_id` / `status_url`. If extraction fails or no match is
   found, the entry stays `unknown` (note `confirmation_pending`) for
   reconciliation. (Desired-state operations confirm differently —
   they record `resulting_state` instead of a status ID/URL; see §7.)
6. **Failure handling** — a failure before reservation leaves the
   entry `planned` and surfaces the error to the caller. A failure
   after reservation but before the attempt record moves the entry to
   `failed`. A failure after the attempt record leaves the entry
   `unknown` for reconciliation. Two overrides apply: a detected
   session expiry moves any `unknown` entry — including a reserved
   entry with no attempt record — to `needs_human` (§8); and the
   outcome is decided by the *final* confirmation state: if the last
   confirmation result is a match, the entry is confirmed even if a
   plugin error occurred afterwards in the same run, while a later
   confirmation request that clears the match and then fails leaves
   the entry `unknown` (`confirmation_pending`). An entry whose
   submit was attempted
   can never be moved to `failed` by the core: it must be reconciled.
   There is no resend path for an `unknown` entry.

### 3.5 Confirmation matching and reconcile

- A candidate item matches when: its author equals the entry's
  `account_id` (case-insensitive, a leading `@` is ignored) and the
  extraction did not flag the author as mismatched; it carries a
  non-empty ID and URL; its timestamp is timezone-aware and falls in
  the window from 2 minutes before `submitted_at` to
  `reconcile_minutes` (default 10) after it; and its body hash equals
  the entry's `body_hash`. For replies and quotes the target item
  itself is excluded, and reply candidates are restricted to items
  that follow the target in the conversation.
- Status IDs already confirmed for another entry of the same service
  are excluded from matching, and the core refuses to confirm the same
  status ID for two entries.
- Entries with an empty body cannot be confirmed by body matching;
  after a successful submit they go to `needs_human` ("Empty body
  prevents automatic confirmation"). `igpost` is the exception: it
  confirms by the new post's code on the profile grid plus the post
  page, so captionless posts can confirm — but that depends on the
  pre-send grid snapshot taken inside the send run, so during a later
  reconcile (a fresh session without the snapshot) a captionless
  `igpost` entry cannot be confirmed automatically.
- `reconcile` re-runs extraction for every `unknown` entry of one
  operation type and profile. A match confirms it (note `reconciled`);
  no match moves it to `needs_human` (note `no matching post found`).
  For replies, a target that has disappeared or changed moves only that
  entry to `needs_human` (note `target_unavailable`) and reconciliation
  continues with the remaining entries; infrastructure or account
  failures abort the run and leave entries `unknown`. The exact
  no-match note varies by operation (note: `no matching draft found` —
  entries without a saved edit URL are settled as `needs_human` with
  that note, without any browser extraction; actions:
  `desired state not present`). `listing` has no reconcile command.

## 4. Rate limiting

### 4.1 Configuration

`config/rate_limits.json` holds `defaults` per operation type,
optional per-profile overrides under `profiles`, and the global
`consecutive_failures`, `reconcile_minutes`, and
`reconcile_max_scrolls` values. Limits are `{hour, day}` pairs;
per-profile overrides may set either key, and the merged values are
validated as non-negative integers when usage is computed. Drafting
only requires that the operation type exists in `defaults`. The
shipped defaults:

| Operation | per hour | per day |
| --- | --- | --- |
| post | 5 | 20 |
| reply | 5 | 20 |
| quote | 5 | 20 |
| reaction | 5 | 12 |
| follow | 5 | 12 |
| note | 2 | 5 |
| listing | 2 | 5 |
| igpost | 5 | 20 |

### 4.2 What counts, and when

- Usage counts entries of the same profile and operation type whose
  `submitted_at` is set — i.e. reserved entries, including ones still
  `unknown`. The hour window is the rolling last 60 minutes; the day
  window is the current local calendar day.
- Capacity is asserted at send start and again at reservation.
- Dry-runs never reserve, so they never consume quota.
- A desired-state operation that finds the state already satisfied
  never reserves either (§7), so it consumes no quota.

### 4.3 Consecutive failures and the halt switch

- Failures of a reserved entry's send increment a persistent
  counter, except refusal paths (a gate refused before acting) and —
  in the composer frame — confirmation failures explicitly flagged
  as profile-extraction errors, which the send flow excludes. Other
  failures of a reserved entry count, including other extraction
  errors; the note and action frames do not apply the extraction
  exclusion. Failures before reservation are not counted. A
  detected session expiry follows its own path (§8) instead: the
  entry moves to `needs_human` and posting halts, without
  incrementing the counter. A
  confirmation recorded with the note `confirmed` (i.e. confirmed
  during the send run itself) resets the counter to 0, as does
  resuming. When the counter reaches `consecutive_failures`
  (default 3), the core halts posting automatically with the reason
  recorded.
- The halt switch is **global** (all profiles, all operation types):
  a `halted.json` file in the state directory. While halted, start,
  reserve, and the submit/action gates refuse with
  `SubmissionRefused`. `halt` / `resume` are available from any
  write-operation subcommand; resuming also resets the failure
  counter. A plugin can force a halt at any time via the `signal`
  primitive (PLUGIN-SPEC.md).

## 5. Account verification (fail-closed)

- The profile registry (`config/profiles.json`) declares, per profile,
  the expected account(s): a primary `expected_account` and optionally
  `expected_accounts`, a list of `{service, account_id}` with at most
  one entry per service. Posting requires an expected account; a draft
  records the account it will post as, and send/reconcile verify that
  it is still the registry's account for that service. Which account a
  draft uses depends on the operation: `post`, `note`, and `listing`
  drafts use the profile's primary `expected_account`, while `reply`,
  `quote`, `igpost`, `reaction`, and `follow` drafts resolve a unique
  (site, account) pair across `expected_accounts`.
- Site resolution: exactly one site definition may match — it must
  define the requested operation and its `account_check.service` must
  equal the account's service. Zero or multiple matches refuse the run.
- Verification evaluates the site definition's `account_check.js` in
  the page and compares the result with the ledger entry's
  `account_id`. The check is polled for up to 10 seconds, tolerating
  transient null results and evaluation errors while the page settles;
  a mismatched account ID, or no valid result within the window,
  refuses the operation (`SubmissionRefused`). Verification runs when
  the session opens and inside the submit gate. Confirmation
  re-verifies for the composer frames (profile/conversation extraction
  verifies the account again); desired-state confirmation instead
  relies on its state checks, and note confirmation relies on the
  draft's URL and title — except during reconciliation, where opening
  the saved edit URL is followed by an explicit account verification.
- Sessions are pinned to an origin: the expected origin is derived
  from the operation's `home_url` (for `listing`, from its
  `sell_url`), navigation is restricted to that origin, and every
  plugin primitive dispatch except `log`/`signal` re-checks that the
  page has not left it. (In the listing frame, `navigate` is handled
  before that re-check — the destination is verified after
  navigation — and the session-expiry check runs on every browser
  dispatch, `log`/`signal` excluded, rather than only at the
  designated points of §8.)
- Read commands are weaker by design: `search` runs with a *soft*
  check (a mismatch is recorded in the result JSON and warned about,
  but the search proceeds). The write path never softens.

## 6. Dry-run

- Every write operation's `send` accepts `--dry-run`. A dry-run runs
  the whole flow — site resolution, settings, account verification,
  composer filling, attachment checks — except the final click: the
  `submit` primitive verifies the composition (account + body) and
  that the submit control is enabled, reports `{dry_run: true}`, and
  the plugin must then discard the composer and acknowledge cleanup
  (`finish_cleanup`). For the composer and note frames, the core
  requires both the submit point reached and the cleanup acknowledged,
  otherwise the dry-run fails. Desired-state dry-runs complete through
  the plugin's state path (`apply` or `confirm_state`); a listing
  dry-run succeeds when the form verification passes.
- A dry-run is a rehearsal of the plugin-side flow, not of the whole
  send: it skips the rate-capacity check, reservation, the real
  submit gate, and confirmation. A successful dry-run therefore does
  not guarantee that a real send will pass those steps.
- A dry-run never reserves, never sets `submitted_at`, and never
  consumes rate quota. The entry stays `planned` (note `dry_run`, or
  `dry_run_failed` with the error recorded). Some early refusals
  (start checks, settings) surface as errors without a
  `dry_run_failed` record, and a detected session expiry records
  `session_expired` instead.
- **Mandatory dry-run period**: new operation types are operated
  dry-run-only until the operator lifts the restriction after
  reviewing the dry-run track record. For most types this is an
  operational rule the core supports (dry-run is always available and
  distinguishable in the ledger history); `listing` enforces it
  structurally in code — it has no submit primitive at all, and
  `send` without `--dry-run` is refused before the ledger or the
  browser is touched.

## 7. Desired-state operations (reaction / follow)

- A draft declares the wanted end state (`liked` / `unliked`,
  `following` / `not_following`). On a real send, the core reads the
  current state from the site definition's state selectors
  (PLUGIN-SPEC.md §5.4) before reserving: if the state already
  matches, the entry moves directly from `planned` to `confirmed`
  with note `already_satisfied` and `resulting_state` recorded — no
  reservation, no quota, no plugin action. (Dry-runs still run the
  plugin and leave the entry `planned`; the send's start checks,
  including rate capacity, run before this state check.)
- Otherwise the flow is the normal one, with the `apply` primitive
  entering an action gate equivalent to the submit gate (halt check,
  reserved-unknown check, single-attempt record; the gate's
  verification covers the account and the target). The current state
  is read immediately before the gate is entered; follow additionally
  re-checks the target button before clicking. Confirmation re-reads
  the state afterwards.
- State detection is fail-closed: for reaction, exactly one element
  may match across the state selectors in total; for follow, exactly
  one button may qualify, identified by its `aria-label` ending with
  the target account (in both cases after a short polling window).
  Anything else is an error: before the plugin starts (initial target
  opening) it aborts the run; during plugin execution it is returned
  to the plugin as an RPC error, which the plugin may handle or
  retry — it is never treated as a known state.

## 8. Session expiry

- A plugin settings file may name a session check
  (`session.expired_check`); the core resolves the name against the
  site definition's `session_checks` map (name → JavaScript).
  Omitting the check is fine; naming a check the site definition does
  not define refuses the settings.
- The check is evaluated at account-verification and extraction
  points in the posting and listing frames; evaluation errors are
  ignored (treated as not expired), and some confirmation paths do
  not evaluate it. On detection the core: halts posting globally with reason
  `session_expired`, records the entry (`unknown` → `needs_human`,
  otherwise a `session_expired` note on the current state), and aborts
  the run.
- Re-login is always a human step. Nothing in the core attempts to
  restore a session automatically.

## 9. Plugin isolation boundary

- A plugin is a Python file inside the local plugin directory
  (`TABCTL_PLUGIN_DIR`, default `~/local`); the core validates that
  the configured filename resolves inside that directory, has a `.py`
  suffix, and exists, before every run.
- Plugins run as separate processes (`python3 -u <plugin>`), speaking
  JSON Lines over stdin/stdout (PLUGIN-SPEC.md §2). The transport
  enforces: a 64 KiB limit on each line the plugin sends (including
  an unfinished buffered line; messages from the core to the plugin
  are not size-limited by the transport), an overall session timeout
  (default 120 s) after which the process is killed, and a clean-exit
  requirement (exit code 0, no trailing partial line). The deadline
  is enforced around transport I/O; a long synchronous primitive
  call is not interrupted mid-flight, so a session can overrun the
  deadline until the call returns.
- The plugin inherits the core's environment with
  `TABCTL_PLUGIN_SETTINGS` removed (other variables are not
  scrubbed), and the plugin never receives file paths for settings or
  configuration. Plugin stderr is inherited by the core process
  (operator-visible); it is not written to the ledger.
- Dispatch errors are returned to the plugin as `{ok: false, error}`;
  the session-expiry and settings-refusal exceptions are the only
  ones that propagate through the transport instead of being returned
  as RPC errors. Of the two, only session expiry changes core state
  (global halt + ledger record); a settings refusal simply aborts
  the run.

---

# コア仕様書（日本語）

この文書は、サイトやプラグインによらず gubernator コアが全ての
書き込み系操作に対して守る約束事（投稿台帳、レート制御、アカウント
照合、ドライランの挙動、セッション切れの扱い、プラグイン隔離の境界）
を仕様として記述するものです。内容は現在の実装の挙動に即しています。
利用者向けの案内は [MANUAL.md](MANUAL.md)、プラグイン作成者向けの
契約は [PLUGIN-SPEC.md](PLUGIN-SPEC.md) を参照してください。

## 1. 範囲と層分け

- コアが持つもの：プロファイル登録表の検証、投稿台帳、レート制御、
  アカウント照合、送信ゲート、照合（reconcile）、プラグイン輸送。
- サイト固有の知識（セレクタ、ID の規則、投稿画面の構造）はサイト
  定義とプラグインに置き、コアの外にあります。ただし、完了確認で
  使うパーマリンクや投稿 URL の慣習に合わせた、サービス寄りの照合
  ヘルパーが少数、セッション側のコードにあります。
- コアの内側には、台帳とここに述べるゲートを通らずに送信する
  コード経路は存在しません。RPC プリミティブ（PLUGIN-SPEC.md）を
  通じて動くプラグインは、コアに依頼することしかできません。
  ただしプラグインは信頼されたローカルコードで、同じ OS ユーザーの
  通常プロセスとして動きます。§9 の隔離はプロセス分離と契約で
  あって、OS レベルのサンドボックスではありません。

## 2. 操作種別

書き込み系の操作は全て同じ枠組みに乗ります。現在の操作種別は次の
とおりです。

| 操作 | 意味 | 完了確認の取得元 |
| --- | --- | --- |
| `post` | 新規投稿（本文と添付最大4件） | 自分のプロフィールフィード |
| `reply` | 特定ポストへの返信 | 対象ポストの会話ページ |
| `quote` | 特定ポストの引用（メディア添付は未対応） | 自分のプロフィールフィード |
| `igpost` | 写真投稿（メディア必須。キャプションは任意） | プロフィールのグリッド＋新規投稿のページ |
| `note` | 記事の下書き保存（タイトル＋本文ファイル）。公開の経路は無い | 保存された下書きの編集 URL＋タイトル読み戻し |
| `listing` | フリマ出品フォームの準備。**送信プリミティブ自体が存在しない** | フォームの読み戻し検証 |
| `reaction` | desired state 方式：対象ポストへのいいね／解除 | 対象上の状態セレクタ |
| `follow` | desired state 方式：アカウントのフォロー／解除 | 対象プロフィール上の状態セレクタ |

読み取り専用コマンド（`extract`、`search`、`asearch`／`adetail`、
`msearch`／`ysearch`）は台帳にもレート枠にも触れません。

## 3. 投稿台帳

### 3.1 保存形式

- 台帳は状態ディレクトリ（`TABCTL_STATE_DIR`、既定はコンテナ内の
  `~/state`）にある追記型の JSON Lines ファイル（`posts.jsonl`）です。
  状態が変わるたびにエントリの完全なスナップショットを1行追加し、
  読み取り側は ID ごとに最後の行を採用します。追記は毎回 flush と
  fsync を行います。
- アクセスは flock によるロックで直列化され、プロファイル単位の
  操作ロックが送信／照合の実行全体を直列化します。
- エントリの項目：`id`（UUID）、`profile`、`service`、`account_id`、
  `body`、`body_hash`、`media`（ファイル名）、`media_hashes`、
  `operation`、`planned_at`、`submitted_at`、`confirmed_at`、
  `status_id`、`status_url`、および `{state, at, note}` の列である
  `history`。操作固有の項目として、`title`（note）、
  `listing_title`／`listing_price`（listing）、
  `reply_to_id`／`reply_to_url`／`reply_to_author`（reply）、
  `quote_of_id`／`quote_of_url`／`quote_of_author`（quote）、
  `target_id`／`target_url`／`target_author` または `target_account`
  （reaction／follow）、`desired`（reaction／follow）があります。
- 下書きの本文やタイトルは、台帳が「何を送ったかの記録」であるため
  設計として台帳に保存されます。プラグイン設定の内容は保存しません。
  設定ファイルを使った場合は、サービス名とファイルの SHA-256 だけ
  を記録します（note `settings_used`）。失敗した実行のエラー文字列
  は、そのまま記録されます。

### 3.2 本文の同一性と添付

- `body_hash` は、空白を正規化した本文（連続する空白を単一スペース
  に畳んだもの）の SHA-256 です。完了確認の照合はハッシュ比較なの
  で、空白の折り返しの違いでは壊れません。
- 添付は投稿メディアのルート（`TABCTL_POST_MEDIA`、既定は
  `~/post_media`）の下に置きます。下書きで指定できるのは最大4件、
  そのルート内の相対パスのみです。SHA-256 は下書き時に記録され、
  送信時とプラグインの添付時に再検証します。内容が変わっていれば
  送信を拒否します。

### 3.3 状態と遷移

状態は `planned`、`unknown`、`confirmed`、`needs_human`、`failed`
です。コアは次の遷移表を強制し、それ以外は拒否します。

| 遷移元 | 遷移先 | 条件 |
| --- | --- | --- |
| planned | planned | ドライラン完了・失敗（note `dry_run`、`dry_run_failed`）、設定・セッション関連の記録 |
| planned | failed | ドライランでない送信が、送信試行の前に失敗した |
| planned | confirmed | `reaction`／`follow` で note `already_satisfied` の場合のみ（§7） |
| planned | unknown | 確保（note `reserved`。`submitted_at` を刻む） |
| unknown | unknown | 試行の記録、`confirmation_pending`、`settings_used` |
| unknown | confirmed | 送信時または照合時に確認が一致した |
| unknown | needs_human | 照合で一致なし、対象が消失、セッション切れ、本文が空で自動確認できない |
| unknown | failed | 送信試行が記録される前に失敗した |

`confirmed`、`needs_human`、`failed` は遷移表の終端で、コアはそこ
から出る遷移を提供しません。「条件」の欄は各遷移を生むフローを
述べたもので、コアが強制するのは遷移元と遷移先の状態と、明示した
特例（`already_satisfied` の近道と、試行済みエントリを `failed` に
しないこと）であり、note の文言ではありません。

### 3.4 送信の流れ

1. **下書き** — `draft` は操作種別、対象の項目、そのサービス向けの
   想定アカウントが登録表にあることを検証し、`planned` のエントリ
   を追加します（note `draft`）。レート枠が設定されていない操作
   種別は下書き自体が作れません。
2. **開始チェック** — エントリが `planned` であること、投稿が停止
   していないこと、同じプロファイルに同じ*送信キー*（操作種別＋
   本文ハッシュ。reply／quote は対象 ID、reaction／follow は対象＋
   望む状態も含む）の `unknown` エントリが無いこと。ドライランで
   ない送信ではレート枠の空きもここで確認します。
3. **確保（reserve）** — 実送信ではエントリを `unknown`（note
   `reserved`）へ進め、`submitted_at` を刻みます。この時点から
   レート枠の消費に数えられます（§4）。
4. **送信ゲート** — プラグインの `submit` プリミティブはコアの送信
   ゲートに入ります。ゲート内では順に：停止フラグの再確認、確保
   済み `unknown` であることの確認、過去の試行が無いことの確認、
   検証コールバック（アカウント照合と、コンポーザを使う操作では
   入力済み本文が下書きと一致することの確認）、試行の台帳記録
   （`submit_attempted`／`action_attempted`）を行い、その後に初めて
   コアがクリックを実行します。試行をクリックの*前*に記録するのは
   意図的で、クリックの最中に落ちてもエントリは `unknown` に残り、
   黙って再送できる状態にはなりません。
5. **完了確認** — クリック後、コアは実ページ（プロフィールフィード、
   対象の会話ページ、操作固有の取得元）を抽出して照合します（§3.5）。
   一致すれば見つけた `status_id`／`status_url` とともに
   `confirmed` へ進めます。抽出に失敗するか一致が無ければ、
   エントリは `unknown`（note `confirmation_pending`）のまま照合
   待ちになります。
6. **失敗の扱い** — 確保より前の失敗はエントリを `planned` のまま
   にして、エラーを呼び出し側へ返します。確保の後・試行記録より
   前の失敗はエントリを `failed` にします。試行記録より後の失敗は
   `unknown` のままにして照合に回します。例外が2つあります。
   セッション切れを検知した場合は、試行記録の無い確保済みエントリ
   を含め、`unknown` のエントリは `needs_human` へ移ります（§8）。
   また、結果は*最後の*完了確認の状態で決まります。最後の確認結果
   が一致であれば、その後の同じ実行内でのプラグインのエラーが
   あってもエントリは確定します。逆に、後の確認要求が一致を取り
   消してから失敗した場合は、エントリは `unknown`
   （`confirmation_pending`）のままになります。送信試行済みの
   エントリをコアが `failed` にすることは決してありません。必ず
   照合を通します。`unknown` のエントリを再送する経路はありません。

### 3.5 完了確認の照合と reconcile

- 照合の条件：候補アイテムの著者がエントリの `account_id` と一致
  し（大小文字を区別せず、先頭の `@` は無視。抽出側で著者不一致の
  印が付いていないこと）、ID と URL が空でないこと、アイテムの
  時刻がタイムゾーン付きで `submitted_at` の2分前から
  `reconcile_minutes`（既定10分）後までの窓に入ること、アイテムの
  本文ハッシュがエントリの `body_hash` と一致すること、です。
  reply と quote では対象アイテム自体を除外し、reply の候補は
  会話の中で対象より後に現れるアイテムに限ります。
- 同じサービスの別エントリで既に `confirmed` になったステータス
  ID は照合対象から除外され、同じステータス ID を2つのエントリで
  確定することもコアが拒否します。
- 本文が空のエントリは本文照合では確定できません。送信成功後は
  `needs_human` になります（"Empty body prevents automatic
  confirmation"）。例外は `igpost` で、プロフィールのグリッド上の
  新規投稿コードと投稿ページで照合するため、キャプション無しの
  投稿も確定できます。ただしそれは送信実行の中で取った送信前の
  グリッドの控えに依存するため、後から reconcile を回す場合
  （控えの無い新しいセッション）には、キャプション無しのエントリは
  自動では確定できません。
- `reconcile` は、1つのプロファイル・1つの操作種別について
  `unknown` の全エントリに抽出を再実行します。一致すれば確定
  （note `reconciled`）、無ければ `needs_human`（note
  `no matching post found`）です。reply で対象が消失・変化して
  いた場合はそのエントリだけを `needs_human`（note
  `target_unavailable`）にして残りの照合を続けます。基盤や
  アカウントの失敗は実行自体を中断し、エントリは `unknown` の
  まま残ります。一致なしの note の文言は操作ごとに異なります
  （note は `no matching draft found` で、保存済み編集 URL の無い
  エントリはブラウザ抽出なしにその note で `needs_human` として
  決着します。actions は `desired state not present`）。
  `listing` に reconcile コマンドはありません。

## 4. レート制御

### 4.1 設定

`config/rate_limits.json` に、操作種別ごとの `defaults`、プロファイル
ごとの上書き（`profiles`）、全体の `consecutive_failures`、
`reconcile_minutes`、`reconcile_max_scrolls` を持ちます。枠は `{hour, day}` のペアで、
プロファイルごとの上書きは片方のキーだけでも構いません。マージ
後の値が非負整数であることは、使用量の計算時に検証されます。
下書きの作成では、その操作種別が `defaults` に存在することだけを
確認します。同梱の既定値は次のとおりです。

| 操作 | 1時間 | 1日 |
| --- | --- | --- |
| post | 5 | 20 |
| reply | 5 | 20 |
| quote | 5 | 20 |
| reaction | 5 | 12 |
| follow | 5 | 12 |
| note | 2 | 5 |
| listing | 2 | 5 |
| igpost | 5 | 20 |

### 4.2 何をいつ数えるか

- 消費に数えるのは、同じプロファイル・同じ操作種別で
  `submitted_at` が刻まれたエントリ（確保済みのもの。`unknown` の
  ままのものも含む）です。1時間の窓は直近60分間のローリング、1日の窓は
  ローカル暦日です。
- 枠の確認は送信開始時と確保時の2回行います。
- ドライランは確保をしないため、枠を消費しません。
- desired state 方式の操作で既に望む状態だった場合も、確保を
  しないため消費しません（§7）。

### 4.3 連続失敗と全停止

- 確保済みエントリの送信の失敗は、永続化されたカウンタを増やし
  ます。ただし、ゲートが動作前に拒否した経路と、コンポーザ系で
  プロフィール抽出エラーとして明示的に印の付いた完了確認の失敗
  は、送信フロー側で除外されます。それ以外の確保済みエントリの
  失敗（他の抽出エラーを含む）は数え、note 系と action 系では
  抽出の除外は適用されません。確保より前の失敗は数えません。
  セッション切れの検知は別の経路（§8）で処理され、エントリは
  `needs_human` へ移り投稿は全停止しますが、カウンタは増え
  ません。note が `confirmed` の確定（送信の実行の中で確定したもの）で
  カウンタは0に戻り、再開時にもリセットされます。カウンタが
  `consecutive_failures`（既定3）に達すると、コアは理由を記録
  して投稿を自動で全停止します。
- 全停止は**全体**（全プロファイル・全操作種別）に効きます。状態
  ディレクトリの `halted.json` です。停止中は開始・確保・送信／
  アクションの各ゲートが `SubmissionRefused` で拒否します。
  `halt`／`resume` は書き込み系のどのサブコマンドからでも実行
  でき、再開時は失敗カウンタもリセットされます。プラグインは
  `signal` プリミティブでいつでも全停止を起こせます
  （PLUGIN-SPEC.md）。

## 5. アカウント照合（フェイルクローズド）

- プロファイル登録表（`config/profiles.json`）は、プロファイル
  ごとに想定アカウントを宣言します。主の `expected_account` と、
  任意の `expected_accounts`（`{service, account_id}` のリスト、
  サービスごとに最大1件）です。投稿には想定アカウントが必須で、
  下書きには投稿に使うアカウントが記録され、送信／照合時に登録表
  の当該サービスのアカウントと一致していることを確認します。
  下書きが使うアカウントは操作によって異なります。`post`、`note`、
  `listing` の下書きは主の `expected_account` を使い、`reply`、
  `quote`、`igpost`、`reaction`、`follow` の下書きは
  `expected_accounts` の中から（サイト，アカウント）の組が一意に
  なるよう解決します。
- サイトの解決：一致するサイト定義はちょうど1つでなければなり
  ません。その定義が要求された操作を定義し、かつ
  `account_check.service` がアカウントのサービスと等しいことが
  条件です。0件でも複数でも実行を拒否します。
- 照合は、サイト定義の `account_check.js` をページ内で評価し、結果
  を台帳エントリの `account_id` と比べます。判定は最大10秒間
  ポーリングし、ページの描画待ちの間の一時的な null や評価エラー
  は許容します。アカウント ID の不一致、または窓の内に有効な結果が
  得られなければ、操作を拒否します（`SubmissionRefused`）。照合は
  セッション開始時と送信ゲート内で実行します。完了確認では、
  コンポーザ系は（プロフィール／会話の抽出時に）再度照合しますが、
  desired state 系の確認は状態の確認で代替し、note の確認は
  下書きの URL とタイトルで代替します。ただし reconcile の場合は
  例外で、保存済み編集 URL を開いた後に明示的なアカウント照合を
  行います。
- セッションは origin に固定されます。想定 origin は操作の
  `home_url`（`listing` では `sell_url`）から導かれ、遷移はその
  origin 内に制限され、`log`／`signal` を除くプラグインの
  プリミティブを処理するたびに、ページが origin を離れていない
  ことを再確認します。（listing の枠組みでは、`navigate` はこの
  再確認より前に処理され、遷移先は遷移後に検証されます。また
  セッション切れ判定は、§8 の定められた地点だけでなく、
  `log`／`signal` を除くブラウザ系の全ての dispatch で実行
  されます。）
- 読み取り系は意図的に弱くしてあります。`search` は*ソフト*な
  照合で、不一致でも結果 JSON に記録して警告するだけで検索は実行
  します。書き込み系で緩めることはありません。

## 6. ドライラン

- 書き込み系の全操作の `send` は `--dry-run` を受け付けます。
  ドライランは最終クリック以外（サイト解決、設定、アカウント照合、
  コンポーザ入力、添付の確認）を全て実行します。`submit`
  プリミティブは構成（アカウント＋本文）を検証し、送信コントロール
  が有効であることを確認して `{dry_run: true}` を返し、プラグインは
  その後コンポーザを破棄してクリーンアップの完了を通知
  （`finish_cleanup`）しなければなりません。コアは「送信地点への
  到達」と「クリーンアップの通知」の両方を要求し、欠ければドライ
  ランは失敗です。
- ドライランはプラグイン側のフローのリハーサルであって、送信全体の
  リハーサルではありません。レート枠の確認、確保、本物の送信
  ゲート、完了確認は省かれます。したがってドライランの成功は、
  実送信でそれらの段階を通ることを保証しません。
- ドライランは確保をせず、`submitted_at` を刻まず、レート枠を消費
  しません。エントリは `planned` のままです（note `dry_run`、失敗
  時はエラーを記録して `dry_run_failed`）。ただし、開始チェックや
  設定の段階での早期の拒否は `dry_run_failed` の記録なしにエラー
  として返ることがあり、セッション切れを検知した場合は
  `session_expired` が記録されます。コンポーザ系と note 系では、
  コアは「送信地点への到達」と「クリーンアップの通知」の両方を
  要求します。desired state 系のドライランはプラグインの状態経路
  （`apply` または `confirm_state`）で完了し、listing のドライラン
  はフォーム検証の合格で成功になります。
- **dry-run 必須期間**：新しい操作種別は、運用者がドライランの
  実績を確認して解除するまで、ドライランのみで運用します。多くの
  種別ではこれはコアが支援する運用ルール（ドライランはいつでも
  使え、台帳の履歴で区別できます）ですが、`listing` はコードで
  構造的に強制しています。送信プリミティブ自体が無く、`--dry-run`
  無しの `send` は台帳やブラウザに触れる前に拒否されます。

## 7. desired state 方式の操作（reaction／follow）

- 下書きでは望む最終状態（`liked`／`unliked`、
  `following`／`not_following`）を宣言します。実送信では、コアは
  確保の前に、サイト定義の状態セレクタ（PLUGIN-SPEC.md §5.4）で
  現在の状態を読みます。既に一致していれば、エントリは `planned`
  から直接 `confirmed` へ進み（note `already_satisfied`、
  `resulting_state` を記録）、確保も枠の消費もプラグインの操作も
  ありません。（ドライランではプラグインは通常どおり動き、エントリ
  は `planned` のままです。送信の開始チェック（レート枠の確認を
  含む）は、この状態確認より前に走ります。）
- 一致していなければ通常の流れで、`apply` プリミティブが送信
  ゲートと等価のアクションゲート（停止確認、確保済み unknown の
  確認、試行は1回だけの記録。ゲートの検証はアカウントと対象に
  ついて行う）に入ります。現在の状態はゲートに入る直前に読み
  ます。follow では加えて、クリックの前に対象ボタンを再確認し
  ます。完了確認では状態を再度読みます。
- 状態の判定はフェイルクローズドです。reaction では、状態
  セレクタ全体で一致する要素がちょうど1つだけのときに限り状態が
  分かったものとします。follow では、`aria-label` が対象
  アカウントで終わるボタンがちょうど1つだけ該当することが条件
  です（いずれも短いポーリングの窓つき）。それ以外はエラーに
  なります。プラグイン開始前（対象を開く段階）では実行が中断
  され、プラグイン実行中では RPC エラーとしてプラグインへ返り、
  プラグインが対処や再試行を選べます。いずれの場合も「分かった
  状態」として扱われることはありません。

## 8. セッション切れ

- プラグイン設定ファイルはセッション判定を名前で参照できます
  （`session.expired_check`）。コアはその名前をサイト定義の
  `session_checks`（名前→JavaScript）で解決します。判定を省略
  するのは構いませんが、指定した名前がサイト定義に無ければ設定
  自体を拒否します。
- 判定は、posting 系と listing 系の枠組みで、アカウント照合と
  抽出の地点で評価されます。評価時の例外は無視され（切れていない
  ものとして扱う）、確認経路によっては評価されないこともあり
  ます。検知したら
  コアは：理由 `session_expired` で投稿を全体に停止し、エントリに
  記録し（`unknown` なら `needs_human`、それ以外は現在の状態に
  `session_expired` の note）、実行を中断します。
- 再ログインは常に人の手で行います。セッションを自動で復旧しよう
  とする仕組みはコアにありません。

## 9. プラグイン隔離の境界

- プラグインはローカルのプラグインディレクトリ
  （`TABCTL_PLUGIN_DIR`、既定は `~/local`）内の Python ファイル
  です。コアは実行のたびに、設定されたファイル名がそのディレクトリ
  内に解決され、`.py` で終わり、実在することを検証します。
- プラグインは別プロセス（`python3 -u <plugin>`）として動き、
  標準入出力の JSON Lines で通信します（PLUGIN-SPEC.md §2）。輸送が
  強制する制限：プラグインが送る行は1行64 KiBまで（未完の行の
  バッファも含む。コアからプラグインへのメッセージに輸送側の
  サイズ制限はありません）、セッション全体のタイムアウト（既定
  120秒。超過したらプロセスを終了）、正常終了の要求（終了コード0、
  末尾に未完の行が無いこと）。期限は輸送の入出力の周りで強制
  されるため、長い同期プリミティブの実行中は割り込まれず、呼び
  出しが戻るまでセッションが期限を超えることがあります。
- プラグインはコアの環境を継承し、そこから
  `TABCTL_PLUGIN_SETTINGS` だけを取り除きます（他の変数は除去
  しません）。設定や構成ファイルのパスをプラグインに渡すことは
  ありません。プラグインの標準エラーはコアのプロセスが継承
  します（運用者には見えます）。台帳には書きません。
- 処理中の例外は `{ok: false, error}` としてプラグインへ返します。
  例外のうちセッション切れと設定拒否だけは、RPC のエラーとして
  返さず輸送を素通りして伝播します。この2つのうち、コアの状態を
  変える（全停止＋台帳記録）のはセッション切れだけで、設定拒否は
  実行を中断するだけです。
