# Token Consumption Comparison: Direct AI Operation vs. gubernator

This document records a comparison run on 2026-12-19: the same set of
read/write tasks on a social service was performed twice, once by an AI
operating the web UI directly, step by step, and once through
gubernator's scripted commands. The point of gubernator is to replace
the AI's per-step round trips with deterministic scripts; this run
measures how large that difference is in practice.

> 日本語版は後半にあります。

## 1. Setup

- **Service**: Bluesky (bsky.app), using an account already logged in
  to a gubernator profile.
- **Method A (direct AI operation)**: the AI operates the Bluesky web
  UI itself — fetching page state, deciding, clicking and typing, one
  step at a time.
- **Method B (gubernator)**: the AI issues only `tabctl` commands
  (`search`, and `post` / `reply` / `reaction` / `follow` as
  draft→send); the browser work is done by the scripts.
- **Task set (identical for both methods, in this order)**:
  1. Search for a keyword and collect 10 results.
  2. Post a fixed test message (wording identical except for a method
     number).
  3. Reply to the post from task 2.
  4. Like the post from task 2.
  5. Follow one public official account.
- **Metrics**: per task, the number of AI turns (tool calls), the total
  characters of tool results returned to the AI, the number of images
  passed to the AI, and the elapsed time. Character counts are a proxy
  for token consumption; no character-to-token conversion is applied,
  and the conclusion is the *ratio* between the methods, not absolute
  token numbers.

## 2. Results

| Method | Task | Turns | Result chars | Images | Elapsed |
| --- | --- | ---: | ---: | ---: | ---: |
| A | 1. Search | 1 | ≈2,800 *1 | 0 | 54 s |
| A | 2. Post | 5 | ≈14,300 *1 | 0 | 574 s *2 |
| A | 3. Reply | 9 | 1,970 | 1 | 86 s |
| A | 4. Like | 2 | 931 | 0 | 16 s |
| A | 5. Follow | 2 | 6,282 | 0 | 30 s |
| B | 1. Search | 1 | 3,771 | 0 | 9 s |
| B | 2. Post | 2 | 1,206 | 0 | 18 s |
| B | 3. Reply | 2 | 1,339 | 0 | 19 s |
| B | 4. Like | 2 | 1,288 | 0 | 13 s |
| B | 5. Follow | 2 | 962 | 0 | 13 s *3 |

| Method | Turns | Result chars | Images | Elapsed |
| --- | ---: | ---: | ---: | ---: |
| A (direct AI operation) | 19 | ≈26,283 | 1 | 760 s |
| B (gubernator) | 9 | 8,566 | 0 | 72 s |
| Ratio (A ÷ B) | ≈2.1× | ≈3.1× | — | ≈10.6× *2 |

All ten tasks succeeded. The test posts were published on Bluesky as
part of the run; whether to delete them afterwards is left to the
account owner.

## 3. Caveats — read the numbers with these in mind

These results are **reference values for a structural comparison, not
a clean measurement**:

- The run took place while other work was running in parallel, and
  Method A was executed in a session that inherited a long context, so
  it ran under conditions expected to make it heavier than a fresh
  session. The
  platform's weekly usage percentage could not be separated for this
  experiment (69% before the run; post-run values were not taken).
- *1: The character counts for A1 and A2 are **estimates**. The
  measurement log was kept in `/tmp`, which was reset mid-run; the
  figures were reconstructed from the outputs retained in the session
  record. Turn counts and elapsed times for A1/A2 are measured values.
- *2: Method A's elapsed time includes time spent investigating and
  recovering from the lost log described above (the two calls spent on
  that investigation are not counted in the turn count). Counting tool
  execution time only, the totals are A ≈100 s vs. B ≈47 s (≈2.1×).
- *3: Method B's follow ended as `already_satisfied`: the account had
  already followed the target during Method A, so gubernator only
  verified the state. The cost of an actual follow operation under
  Method B was therefore not measured.
- Image inputs (screenshots) are not counted in the character totals,
  so Method A's consumption is *understated*; the comparison is
  conservative in gubernator's disfavour on this point.
- Bluesky's web UI differs in DOM size from other services; the ratios
  indicate the structural difference for this class of routine
  read/write work and should not be extrapolated numerically to other
  sites.

Even with these caveats, the structural gap is clear: roughly half the
turns and one third of the returned characters for the same work.

---

# トークン消費の比較：AI 直接操作と gubernator

このドキュメントは、2026-12-19 に実施した比較の記録です。同じ
読み書き作業一式を、AI が Web UI を直接1手ずつ操作する方式と、
gubernator のスクリプト化されたコマンドで実行する方式の2通りで
行いました。gubernator の狙いは、AI の手順ごとの往復を決定的な
スクリプト実行に置き換えることです。本記録は、その差が実地で
どれくらいになるかを測ったものです。

## 1. 実験の条件

- **対象サービス**：Bluesky（bsky.app）。gubernator のプロファイルに
  ログイン済みのアカウントを使用。
- **方式A（AI 直接操作）**：AI が Bluesky の Web UI を自分で操作
  する。ページ状態を取得し、判断し、クリックと入力を1手ずつ進める。
- **方式B（gubernator）**：AI は `tabctl` コマンド（`search` と、
  `post`／`reply`／`reaction`／`follow` の draft→send）を発行する
  だけで、ブラウザ操作はスクリプトが決定的に行う。
- **作業セット（両方式で同一、この順に実施）**：
  1. キーワードで検索し、結果を10件集める
  2. 固定文のテスト投稿を1件（文面は方式番号のみ差し替え）
  3. 作業2の自分の投稿へ返信を1件
  4. 作業2の自分の投稿にいいねを1件
  5. 公開されている公式アカウントを1件フォロー
- **測定指標**：作業ごとに、AI のターン数（ツール呼び出し数）、
  AI に返ったツール結果の総文字数、画像として AI に渡った枚数、
  所要時間を数える。文字数はトークン消費の代理指標であり、
  文字数からトークン数への換算は行わない。結論は方式間の
  **倍率**に留め、絶対値は主張しない。

## 2. 結果

| 方式 | 作業 | ターン数 | ツール結果の総文字数 | 画像枚数 | 所要時間 |
| --- | --- | ---: | ---: | ---: | ---: |
| A | 1 検索 | 1 | 約2,800 ※1 | 0 | 54秒 |
| A | 2 投稿 | 5 | 約14,300 ※1 | 0 | 574秒 ※2 |
| A | 3 返信 | 9 | 1,970 | 1 | 86秒 |
| A | 4 いいね | 2 | 931 | 0 | 16秒 |
| A | 5 フォロー | 2 | 6,282 | 0 | 30秒 |
| B | 1 検索 | 1 | 3,771 | 0 | 9秒 |
| B | 2 投稿 | 2 | 1,206 | 0 | 18秒 |
| B | 3 返信 | 2 | 1,339 | 0 | 19秒 |
| B | 4 いいね | 2 | 1,288 | 0 | 13秒 |
| B | 5 フォロー | 2 | 962 | 0 | 13秒 ※3 |

| 方式 | ターン数合計 | 総文字数合計 | 画像枚数合計 | 所要時間合計 |
| --- | ---: | ---: | ---: | ---: |
| A（AI 直接操作） | 19 | 約26,283 | 1 | 760秒 |
| B（gubernator） | 9 | 8,566 | 0 | 72秒 |
| 倍率（A ÷ B） | 約2.1倍 | 約3.1倍 | ― | 約10.6倍 ※2 |

全10作業が成功しました。テスト投稿は実験の一環として Bluesky に
公開されています。実施後に削除するかどうかはアカウントの持ち主の
判断に委ねられています。

## 3. 位置づけと限界（数値の読み方）

本結果は純粋な実測ではなく、**構造比較の参考値**です。

- 実施中は並行して他の作業が動いている環境であり、方式Aは長い
  文脈を引き継いだセッションで実施したため、通常の新規セッション
  より重く出る条件でした。プラットフォームの週間使用率（%）は
  本実験分だけを切り分けられません（実施前 69%。実施後の値は
  取得していません）。
- ※1：A1・A2 の文字数は**推定値**です。計測ログを置いた /tmp が
  実施中にリセットされ消失したため、セッション記録に残る受領
  出力から見積もったものです。ターン数と所要時間は A1・A2 分も
  実測です。
- ※2：方式Aの所要時間には、上記のログ消失の調査・復旧という
  計測基盤側の対応時間が混入しています（その2コールはターン数に
  含めていません）。ツール実行時間だけの単純合計では A 約100秒／
  B 約47秒（約2.1倍）です。
- ※3：方式Bのフォローは `already_satisfied` で終わりました。
  方式Aの時点で同一アカウントが対象をフォロー済みだったため、
  gubernator は状態確認のみで confirmed になっています。方式Bの
  フォロー実操作そのものの消費は測れていません。
- 画像入力（スクリーンショット）は文字数に含まれないため、方式Aの
  消費は実際より小さく出ています。この点で比較は gubernator 側に
  不利な（保守的な）方向に出ています。
- Bluesky の Web UI は他サービスと DOM の規模が違うため、倍率は
  「この種の定型読み書き作業での構造的な差」の目安であり、他の
  サイトへ数値をそのまま外挿はできません。

これらの留保を差し引いても、同じ作業に対してターン数で約半分、
返ってくる文字数で約3分の1という構造の差は見えています。
