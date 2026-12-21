# 仕様: 次のアクション（期限・完了状態）

| 項目 | 内容 |
|---|---|
| 対象 Issue | #73 次のアクション（期限・完了状態）を保存できるようにする |
| 状態 | レビュー待ち |
| 作成日 | 2026-12-21 |
| 関連 | 学習ドキュメント [32-next-actions.md](../32-next-actions.md)、[conversations.md](./conversations.md)、[conversation-participants.md](./conversation-participants.md)、[idempotency.md](./idempotency.md) |

この仕様は、実装・テスト・レビューの基準です。方式の選定理由は学習ドキュメントに書き、ここには書きません。
表記（必須・推奨、要件 ID）は [specs/README.md](./README.md) に従います。

---

## 1. 範囲

### 1.1 この仕様に含むもの

- 会話記録にひもづけて、次のアクション（「金曜までに資料を送る」）の内容と期限を登録・編集・削除すること
- 完了にする・未完了に戻すこと
- 自分の未完了（または完了済み）のアクションを、会話をまたいで一覧にすること。一覧から元の会話を開けること

### 1.2 この仕様に含まないもの

| 項目 | 扱い |
|---|---|
| 要約の「次にすること」からの候補づくり | 行わない（#26 の要約から作れるかは別に考える） |
| 期限の通知・リマインダー | 行わない |
| 期限に時刻を持たせること | 行わない。日付だけ（`NACT-04`） |
| 担当者を別のユーザーにすること | 行わない。登録した本人のもの |
| 繰り返しのアクション | 行わない |

---

## 2. データ

### 2.1 `next_actions`（モデル `app/models/next_action.py` の `NextAction`）

| 列 | 型 | NULL | 備考 |
|---|---|---|---|
| `id` | integer | × | 主キー |
| `conversation_id` | integer | × | `conversations.id`。会話記録を消すと一緒に消える（`ON DELETE CASCADE`）。索引あり |
| `content` | varchar(200) | × | 内容 |
| `due_date` | date | ○ | 期限（日本時間の日付）。NULL は「期限なし」 |
| `completed_at` | timestamptz | ○ | 完了にした日時。NULL は未完了 |
| `created_at` | timestamptz | × | 既定 `now()` |
| `updated_at` | timestamptz | × | 既定 `now()`。更新のたびに変わる |

- **NACT-01** アクションの持ち主は、ひもづく会話記録の持ち主（`conversations.owner_id`）とする。アクションの行には持ち主の列を持たない。
- **NACT-02** 会話記録を消すと、その会話のアクションも消える。名刺を消して会話の参加者が 0 人になっても、会話が残る限りアクションは残る。

---

## 3. API

すべてログインが必要（401）。ログイン中のユーザーの会話記録のアクションだけを扱う。

| メソッド | パス | 役割 |
|---|---|---|
| POST | `/conversations/{conversation_id}/next-actions` | 登録 |
| GET | `/conversations/{conversation_id}/next-actions` | その会話のアクションの一覧 |
| GET | `/next-actions` | 会話をまたいだ一覧（未完了・完了済み） |
| PATCH | `/next-actions/{next_action_id}` | 内容・期限の編集、完了・未完了の切り替え |
| DELETE | `/next-actions/{next_action_id}` | 削除 |

- **NACT-03** 会話記録が無い・他のユーザーのものなら、404（`CONV-13` と同じ本文）を返す。アクションが無い・他のユーザーのものなら、404 と `{"detail": "次のアクションが見つかりません (id=<id>)"}` を返す。どちらも「無い」と「他人のもの」を区別しない。

### 3.1 形

`NextActionRead`:

| 項目 | 型 | 内容 |
|---|---|---|
| `id` | integer | |
| `conversation_id` | integer | ひもづく会話記録 |
| `content` | string | 内容 |
| `due_date` | date \| null | 期限（`YYYY-MM-DD`） |
| `completed` | boolean | 完了しているか（`completed_at` が NULL でないか） |
| `completed_at` | datetime \| null | 完了にした日時 |
| `created_at` | datetime | |
| `updated_at` | datetime | |

`NextActionListItemRead`（`GET /next-actions` の 1 件）: `NextActionRead` の項目に、元の会話の手がかり `conversation` を足したもの。

| 項目 | 型 | 内容 |
|---|---|---|
| `conversation.id` | integer | 会話記録の ID（`GET /conversations/{id}` で開ける） |
| `conversation.met_at` | datetime | 会った日時 |
| `conversation.event_name` | string \| null | イベント名 |
| `conversation.participant_card_ids` | integer[] | 参加者の名刺 ID（昇順。`PART-34` と同じ） |

- **NACT-04** `due_date` は日付だけを持ち、時刻と時差を持たない。受け取った日付をそのまま保存して返す。
- **NACT-05** `content` は前後の空白を除いて 1〜200 文字とする。空・空白だけ・200 文字超は 422。

### 3.2 登録（`POST /conversations/{conversation_id}/next-actions`）

入力（`NextActionCreate`）: `content`（必須）、`due_date`（省略可、null 可）。定義に無い項目は 422（`extra="forbid"`）。

- **NACT-06** 成功時は 201 と `NextActionRead` を返す。登録したアクションは未完了とする。
- **NACT-07** `Idempotency-Key` ヘッダーを**必須**とする（[idempotency.md](./idempotency.md) `IDEM-03`）。同じキーでの再送は、もう 1 件作らずに初回のアクションを返す（`IDEM-16`）。

### 3.3 会話ごとの一覧（`GET /conversations/{conversation_id}/next-actions`）

- **NACT-08** その会話のアクションをすべて（未完了・完了済みの両方）`NextActionRead[]` で返す。並び順は未完了が先、未完了の中は期限の早い順（期限なしは最後）、完了済みの中は完了の新しい順。それでも同じなら `id` の昇順。

### 3.4 会話をまたいだ一覧（`GET /next-actions`）

| パラメータ | 型 | 既定 | 意味 |
|---|---|---|---|
| `status` | `open` \| `completed` | `open` | 未完了だけか、完了済みだけか |
| `limit` | integer | 50 | 1〜100 |
| `offset` | integer | 0 | 0 以上 |

- **NACT-09** ログイン中のユーザーのアクションのうち、`status` に当てはまるものを `NextActionListItemRead[]` で返す。`status` が `open`・`completed` 以外なら 422。
- **NACT-10** `open` は期限の早い順（期限なしは最後）、同じなら `id` の昇順。`completed` は完了の新しい順、同じなら `id` の降順。
- **NACT-11** 名刺・会話・アクションの数によらず、問い合わせの回数を決まった数にする（N+1 にしない）。

### 3.5 編集（`PATCH /next-actions/{next_action_id}`）

入力（`NextActionUpdate`）: `content`・`due_date`・`completed` のどれも省略可。定義に無い項目は 422。

- **NACT-12** 送った項目だけを変える。`due_date` に `null` を送ると期限を外す（省略とは区別する）。`content` と `completed` に `null` は送れない（422）。`completed` は真偽値だけを受け付け、`"yes"`・`1` などは 422 とする。
- **NACT-13** `completed: true` で完了にする。もう完了していれば `completed_at` を変えない（最初に完了にした日時を残す）。同時に完了にするリクエストが来ても同じとする。`completed: false` で未完了に戻し、`completed_at` を NULL にする。
- **NACT-14** 成功時は 200 と `NextActionRead` を返す。

### 3.6 削除（`DELETE /next-actions/{next_action_id}`）

- **NACT-15** 成功時は 204 を返し、本文を空にする。

---

## 4. テスト

| ファイル | 対象 | 必要なもの |
|---|---|---|
| `tests/test_next_actions.py` | 5 本のエンドポイント、会話の削除 | PostgreSQL |

| ID | 確認すること | 要件 |
|---|---|---|
| T-01 | 登録すると 201 で、未完了・期限つきで返り、会話ごとの一覧に出る | NACT-06、NACT-08 |
| T-02 | 期限は省略できる（null） | NACT-04 |
| T-03 | `content` が空・空白だけ・201 文字は 422。前後の空白は除かれる。定義に無い項目も 422 | NACT-05 |
| T-04 | `Idempotency-Key` が無ければ 422。同じキーで送り直しても 1 件のまま | NACT-07 |
| T-05 | 他のユーザーの会話への登録・一覧は 404 | NACT-03 |
| T-06 | 完了にすると未完了の一覧から消え、完了済みの一覧に出る。再取得しても戻らない | NACT-09、NACT-13 |
| T-07 | 完了済みをもう一度完了にしても `completed_at` は変わらない。未完了に戻すと NULL | NACT-13 |
| T-08 | `due_date` に null を送ると期限が外れ、省略すると変わらない。`content` の null は 422 | NACT-12 |
| T-09 | 未完了の一覧は期限の早い順で、期限なしは最後。完了済みは完了の新しい順 | NACT-10 |
| T-10 | 一覧の 1 件に元の会話の ID・会った日時・参加者の名刺 ID が入る | NACT-09 |
| T-11 | 他のユーザーのアクションは一覧に出ず、編集・削除は 404 | NACT-03 |
| T-12 | 削除すると 204 で、一覧から消える | NACT-15 |
| T-13 | 会話記録を消すと、そのアクションも消える | NACT-02 |
| T-14 | `status` が不正なら 422。`limit`・`offset` で区切れる | NACT-09 |
| T-15 | アクションが 1 件でも 5 件でも、一覧の SELECT の本数が同じ | NACT-11 |
| T-16 | 会話ごとの一覧は、未完了（期限順）→ 完了済み（新しい順）の順 | NACT-08 |
| T-17 | 読んだあとに別のリクエストが完了にしていても、その日時を上書きしない | NACT-13 |
| T-18 | 会話ごとの一覧で、完了の日時が同じものは期限によらず `id` の昇順 | NACT-08 |
| T-19 | `completed` に真偽値以外（`"yes"`・`1` など）を送ると 422 | NACT-12 |
| T-20 | 同じキーを別の会話に使うと 409、消したあとの再送は 404 | NACT-07 |
| T-21 | 会話をまたいだ一覧の SQL に、文字起こしの列を含めない | NACT-11 |

---

## 5. 変更履歴

| 日付 | 内容 |
|---|---|
| 2026-12-21 | 初版（#73） |
| 2026-12-21 | レビューを受けて、`NACT-12` に `completed` の型を、`NACT-13` に同時のリクエストの扱いを追記。T-17〜T-21 を追加 |
