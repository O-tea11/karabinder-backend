# 仕様: 会話記録（conversations）

| 項目 | 内容 |
|---|---|
| 対象 Issue | #11 テーブルの追加（API は #12、名刺の詳細に含めるのは #13） |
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

### 1.2 この仕様に含まないもの

| 項目 | 扱い |
|---|---|
| 会話記録の API（追加・取得） | #12 |
| 名刺の詳細に会話記録を含めて返す | #13 |
| 「最後に会った日」順の並べ替え | #14 |
| 自由メモ | #15 |
| 録音のアップロード、文字起こし、要約 | #20、#25、#26 |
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
| `audio_url` | varchar(1024) | 可 | 録音の場所（オブジェクトストレージのキー） |
| `transcript` | text | 可 | 文字起こしの全文 |
| `summary` | text | 可 | 要約 |
| `created_at` | timestamptz | 不可 | 登録日時。DB が入れる |
| `updated_at` | timestamptz | 不可 | 最終更新日時。DB が入れる |

- **CONV-01** 必須の列は `card_id` と `met_at` だけとする。録音を始めた時点では文字起こしも要約も無いため、途中の状態を保存できるようにする。
- **CONV-02** `transcript` と `summary` は `text` とし、文字数の上限を設けない。
- **CONV-03** 持ち主（`owner_id`）は持たない。会話記録は必ず名刺にひもづくため、持ち主は名刺をたどって決める（[cards.md](./cards.md) §10.1）。
- **CONV-04** 日時の列は `timestamptz`（`DateTime(timezone=True)`）とする。API で受け取る日時はタイムゾーンを必須とする（[cards.md](./cards.md) CARD-07 と同じ）。

---

## 3. 名刺との関係

- **CONV-05** 名刺を削除すると、その名刺の会話記録も削除される（外部キーの `ON DELETE CASCADE`）。
- **CONV-06** 1 枚の名刺に複数の会話記録を持てる（1 対多）。
- **CONV-07** `Card.conversations` と `Conversation.card` で互いにたどれる。
- **CONV-08** `Card.conversations` は `met_at` の降順（同じ値のときは `id` の降順）に並べる。
- **CONV-09** 存在しない `card_id` の会話記録は保存できない（外部キー制約）。

---

## 4. テスト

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

---

## 5. 変更履歴

| 日付 | 内容 |
|---|---|
| 2026-12-08 | 初版（#11 のテーブル追加） |
| 2026-12-08 | セルフレビューで追記: テストに渡る DB が空であることの確認（tests/test_db_isolation.py）|
