# 仕様: 会話記録（conversations）

| 項目 | 内容 |
|---|---|
| 対象 Issue | #11 テーブルの追加、#12 API（名刺の詳細に含めるのは #13） |
| 状態 | レビュー待ち |
| 作成日 | 2026-12-08 |
| 関連 | 学習ドキュメント [10-phase4-conversations.md](../10-phase4-conversations.md)（方式を選んだ理由）、[cards.md](./cards.md)（名刺）、#12〜#15、#20（録音のアップロード）、#25（文字起こし）、#26（要約） |

この仕様は、実装・テスト・レビューの基準です。方式の選定理由は学習ドキュメントに書き、ここには書きません。
表記（必須・推奨、要件 ID）は [specs/README.md](./README.md) に従います。

---

## 1. 範囲

### 1.1 この仕様に含むもの

- `conversations` テーブルと `Conversation` モデル
- 名刺（`cards`）との関係と、名刺を削除したときの扱い
- 会話記録の追加・一覧・編集・削除の API

### 1.2 この仕様に含まないもの

| 項目 | 扱い |
|---|---|
| 名刺の詳細に会話記録を含めて返す | #13 |
| 「最後に会った日」順の並べ替え | #14 |
| 自由メモ | [notes.md](./notes.md)（#15） |
| 録音のアップロードと取得 | [conversation-audio.md](./conversation-audio.md)（#20） |
| 文字起こし、要約 | #25、#26 |
| 話者の分離、課題の抽出、ベクトル検索 | #25、#27、#30、#31 |

---

## 2. データ

テーブルは `conversations`、モデルは `app/models/conversation.py` の `Conversation`。

| 列 | 型 | NULL | 備考 |
|---|---|---|---|
| `id` | integer | 不可 | 主キー。DB が採番する |
| `card_id` | integer | 不可 | `cards.id` への外部キー。インデックスあり |
| `met_at` | timestamptz | 不可 | 会った日時。インデックスあり |
| `event_name` | varchar(255) | 可 | イベント名（「◯◯展示会」など） |
| `audio_key` | varchar(1024) | 可 | 録音の場所（オブジェクトストレージのキー）。詳細は [conversation-audio.md](./conversation-audio.md) |
| `transcript` | text | 可 | 文字起こしの全文 |
| `summary` | text | 可 | 要約 |
| `classified_at` | timestamptz | 可 | タグと業界を推定した日時（#29。[auto-tagging.md](./auto-tagging.md) `ATG-15`） |
| `created_at` | timestamptz | 不可 | 登録日時。DB が入れる |
| `updated_at` | timestamptz | 不可 | 最終更新日時。DB が入れる |

- **CONV-01** 必須の列は `card_id` と `met_at` だけとする。録音を始めた時点では文字起こしも要約も無いため、途中の状態を保存できるようにする。
- **CONV-02** `transcript` と `summary` は `text` とし、文字数の上限を設けない。
- **CONV-03** 持ち主（`owner_id`）は持たない。会話記録は必ず名刺にひもづくため、持ち主は名刺をたどって決める（[cards.md](./cards.md) §10.1）。
  - #67 で変更: 参加者が 0 人になりうるため、`conversations.owner_id` を持つ（[conversation-participants.md](./conversation-participants.md) `PART-06`）。
- **CONV-04** 日時の列は `timestamptz`（`DateTime(timezone=True)`）とする。API で受け取る日時はタイムゾーンを必須とする（[cards.md](./cards.md) CARD-07 と同じ）。

---

## 3. 名刺との関係

- **CONV-05** 名刺を削除すると、その名刺の会話記録も削除される（外部キーの `ON DELETE CASCADE`）。
  - #67 で変更: 会話は削除せず、その名刺の参加関係だけを消す（[conversation-participants.md](./conversation-participants.md) `PART-12`）。
- **CONV-06** 1 枚の名刺に複数の会話記録を持てる（1 対多）。
- **CONV-07** `Card.conversations` と `Conversation.card` で互いにたどれる。
- **CONV-08** `Card.conversations` は `met_at` の降順（同じ値のときは `id` の降順）に並べる。
- **CONV-09** 存在しない `card_id` の会話記録は保存できない（外部キー制約）。

---

## 4. API

ログインが必須で、ログイン中のユーザーの名刺の会話記録だけを扱う。

| メソッド | パス | 役割 |
|---|---|---|
| POST | `/cards/{card_id}/conversations` | 追加 |
| GET | `/cards/{card_id}/conversations` | 一覧（新しい順・文字起こしなし） |
| GET | `/conversations/{conversation_id}` | 1 件取得（文字起こしつき） |
| PATCH | `/conversations/{conversation_id}` | 編集 |
| DELETE | `/conversations/{conversation_id}` | 削除 |

- **CONV-10** 追加と一覧は名刺の下（`/cards/{card_id}/conversations`）に置く。編集と削除は会話記録を直接指す（`/conversations/{conversation_id}`）。
- **CONV-11** すべてログインを必須とする。未ログイン・トークンが不正な場合は 401 を返す（[auth.md](./auth.md) §5.3 と同じ）。
- **CONV-12** 名刺がログイン中のユーザーのものでない場合、存在しない場合と同じ 404（本文も同じ）を返す（[cards.md](./cards.md) CARD-47 と同じ）。
- **CONV-13** 会話記録がログイン中のユーザーのものでない場合、存在しない場合と同じ 404 を返す。本文は `{"detail": "会話記録が見つかりません (id=<id>)"}` とする。
- **CONV-14** 入力（`ConversationCreate` / `ConversationUpdate`）に `card_id` を含めない。どの名刺に付けるかは URL で決める。
- **CONV-15** 出力（`ConversationRead`）には `card_id` を含める。編集・削除が `/conversations/{id}` で行われるため、クライアントが親を知る必要がある。
  - #67 で変更: `participant_card_ids` を足し、`card_id` は互換のための値（最小の参加名刺 ID、参加者なしは `null`）にする（[conversation-participants.md](./conversation-participants.md) `PART-34`・`PART-35`）。

### 4.0 出力の 2 つの形

| 形 | 文字起こし | 使う場所 |
|---|---|---|
| `ConversationSummaryRead` | 含まない | 一覧、名刺の詳細（`CardDetailRead`） |
| `ConversationRead` | 含む | 1 件取得、追加、編集 |

- **CONV-27** 一覧と名刺の詳細では `transcript` を返さない。`transcript` は上限のない列で、一覧に含めると応答の大きさに上限が無くなるため。
- **CONV-28** 全文は 1 件取得（`GET /conversations/{conversation_id}`）で返す。
- **CONV-29** `summary`（要約）は、どちらの形にも含める。一覧で読むのは要約であるため。
- **CONV-31** `audio_url`（録音を取得する API の相対パス）も、どちらの形にも含める。入力には含めない（[conversation-audio.md](./conversation-audio.md) AUD-04〜AUD-06）。

### 4.1 追加（`POST /cards/{card_id}/conversations`）

- **CONV-16** 成功時は 201 を返し、本文に追加された会話記録（`ConversationRead`）を入れる。
- **CONV-17** 必須の入力は `met_at` だけとする。

| 応答 | 条件 |
|---|---|
| 201 | 追加できた |
| 401 | 未ログイン |
| 404 | 名刺が無い、または他のユーザーの名刺 |
| 422 | `met_at` が無い、タイムゾーンが無い、`event_name` が 255 文字超 など |

### 4.2 一覧（`GET /cards/{card_id}/conversations`）

- **CONV-18** `met_at` の降順（同じ値のときは `id` の降順）に並べた配列を返す。
- **CONV-19** 会話記録が 0 件のときは、200 と空の配列を返す。名刺そのものが無い場合は 404 とする。
- **CONV-20** ページ分けは行わない。1 人の相手と会う回数は限られるため。

> **解決済み（#13）**: 一覧が `transcript` を含むと応答の大きさに上限が無くなる問題（実測で 5 万文字 × 20 件が約 3.0 MB）は、一覧用の出力を `ConversationSummaryRead`（文字起こしなし）にし、全文を 1 件取得で返す形にして解決した（CONV-27〜CONV-30）。1 件が小さくなったため、ページ分けは引き続き行わない。

### 4.3 1 件取得（`GET /conversations/{conversation_id}`）

- **CONV-30** 成功時は 200 を返し、本文に `transcript` を含む会話記録（`ConversationRead`）を入れる。

| 応答 | 条件 |
|---|---|
| 200 | 見つかった |
| 401 | 未ログイン |
| 404 | 会話記録が無い、または他のユーザーの会話記録 |
| 422 | `conversation_id` が整数でない |

### 4.4 編集（`PATCH /conversations/{conversation_id}`）

- **CONV-21** 入力（`ConversationUpdate`）は全項目を省略可とし、送られた項目だけを更新する（[cards.md](./cards.md) CARD-31・32 と同じ）。
- **CONV-22** `met_at` に `null` を送った場合は 422 を返す（NOT NULL の列のため消せない）。
- **CONV-23** 存在しない id への編集で、新しい会話記録を作らない（404 を返す）。

### 4.5 削除（`DELETE /conversations/{conversation_id}`）

- **CONV-24** 成功時は 204 を返し、本文を空にする。
- **CONV-25** 会話記録だけを削除し、名刺は削除しない。
- **CONV-26** 名刺を削除したときは、その会話記録も API から見えなくなる（CONV-05 の DB 側の `ON DELETE CASCADE`）。

---

## 5. テスト

本物の PostgreSQL に接続して確認する（モックしない）。

| ID | 確認すること | 要件 |
|---|---|---|
| T-01 | 全列を入れて保存し、読み直せる。`created_at` / `updated_at` が入る | §2 |
| T-02 | `card_id` と `met_at` だけで保存できる | CONV-01 |
| T-03 | `met_at` に渡した時刻が、同じ瞬間を指す値として保存される | CONV-04 |
| T-04 | 10 万文字の `transcript` が切り詰められずに保存される | CONV-02 |
| T-05 | `Card.conversations` と `Conversation.card` で互いにたどれる | CONV-07 |
| T-06 | 1 枚の名刺に 3 件の会話記録を持てる | CONV-06 |
| T-07 | `Card.conversations` が新しい順に並ぶ | CONV-08 |
| T-08 | 名刺を ORM で削除すると会話記録も消える | CONV-05 |
| T-09 | 生の SQL で名刺を削除しても会話記録が消える（DB 側の `ON DELETE CASCADE`） | CONV-05 |
| T-10 | 削除が他の名刺の会話記録に影響しない | CONV-05 |
| T-11 | 存在しない `card_id` では保存できない | CONV-09 |
| T-12 | `met_at` を省略すると保存できない | CONV-01 |

テストは `tests/test_conversations_model.py`。API がまだ無いため、`db_session` を使ってモデルと DB の層だけを確かめる。

`tests/test_db_isolation.py` は、テストに渡る DB が空であること（テストの中で `rollback` したあとも空であること）を確かめる。T-11 と T-12 がセッションを `rollback` するため、その前提を壊さないようにする。

API のテストは `tests/test_conversations_api.py`。

| ID | 確認すること | 要件 |
|---|---|---|
| T-13 | `met_at` だけで追加でき、201 と `card_id` を含む結果が返る | CONV-16, CONV-17 |
| T-14 | 全項目を送ると、そのまま保存されて返る | §2 |
| T-15 | `met_at` が無い / タイムゾーンが無い場合は 422 | CONV-17, CONV-04 |
| T-16 | 存在しない名刺への追加は 404 | CONV-12 |
| T-17 | 本文の `card_id` は無視され、URL の名刺に付く | CONV-14 |
| T-18 | 0 件の一覧は 200 と空の配列。存在しない名刺の一覧は 404 | CONV-19 |
| T-19 | 一覧が `met_at` の降順に並ぶ（登録順ではない） | CONV-18 |
| T-20 | 他の名刺の会話記録が混ざらない | §3 |
| T-21 | 編集は送った項目だけを変え、`null` で任意項目を消せる | CONV-21 |
| T-22 | `met_at` に `null` は 422。空の本文は 200 で変化なし | CONV-22, CONV-21 |
| T-23 | 存在しない会話記録の編集は 404 | CONV-23 |
| T-24 | 削除は 204 で本文が空。2 回目は 404。名刺は残る | CONV-24, CONV-25 |
| T-25 | 名刺を削除すると会話記録も見えなくなる | CONV-26 |
| T-26 | 4 本すべて未ログインでは 401 | CONV-11 |
| T-27 | 他のユーザーの名刺への追加・一覧は 404 | CONV-12 |
| T-28 | 他のユーザーの会話記録の編集・削除は 404 で、内容も変わらない | CONV-13 |
| T-29 | `/openapi.json` に 5 本が載り、入力に `card_id` が無く出力にはある | CONV-14, CONV-15 |
| T-30 | 一覧の各要素に `transcript` が無く、`summary` はある | CONV-27, CONV-29 |
| T-31 | 1 件取得は `transcript` を返す | CONV-28, CONV-30 |
| T-32 | 存在しない / 他のユーザーの会話記録の 1 件取得は 404 | CONV-13, CONV-30 |

---

## 6. 変更履歴

| 日付 | 内容 |
|---|---|
| 2026-12-08 | 初版（#11 のテーブル追加） |
| 2026-12-08 | セルフレビューで追記: テストに渡る DB が空であることの確認（tests/test_db_isolation.py）|
| 2026-12-08 | #12 の API（第 4 章 CONV-10〜CONV-26、テスト T-13〜T-29）を追加 |
| 2026-12-09 | #13 で出力を 2 つの形に分け（CONV-27〜CONV-29）、1 件取得（CONV-30）を追加。CONV-20 の未解決事項を解決済みにした |
| 2026-12-11 | #20 で `audio_url` 列を `audio_key` に改名し、入力から外した（CONV-31）。録音の API は conversation-audio.md に分けた |
| 2026-12-08 | セルフレビューで追記: 一覧の応答の大きさ（CONV-20 の注記）を #13 で決める未解決事項として記録 |
| 2026-12-17 | `classified_at` を追加（#29、`ATG-15`）。推定を会話記録ごとに 1 度だけにするため |
| 2026-12-19 | 会話の出力（`ConversationSummaryRead`・`ConversationRead`）に `tags` を追加（#71、[conversation-tags.md](./conversation-tags.md) `CTAG-15`） |
| 2026-12-20 | #67 で `card_id` を廃止し、参加者の表（`conversation_participants`）と `owner_id` に移す。CONV-03・CONV-05・CONV-15 に変更の注記を入れた（[conversation-participants.md](./conversation-participants.md)） |
