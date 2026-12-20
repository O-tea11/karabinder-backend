# 仕様: 会話の参加者（conversation_participants）

| 項目 | 内容 |
|---|---|
| 対象 Issue | #67 |
| 状態 | 作業中 |
| 作成日 | 2026-12-20 |
| 関連 | 学習ドキュメント [27-conversation-participants.md](../27-conversation-participants.md)（方式を選んだ理由）、[conversations.md](./conversations.md)（会話記録）、[people.md](./people.md)（#66 人物）、[cards.md](./cards.md)、[draft-message.md](./draft-message.md)（#34 お礼メール）、#68（再送キー）・#69（名刺なしの会話）は別 Issue |

この仕様は、実装・テスト・レビューの基準です。方式の選定理由は学習ドキュメントに書き、ここには書きません。
表記（必須・推奨、要件 ID）は [specs/README.md](./README.md) に従います。

フロントからの提案（2026-12-20 受領、`67-participants.md` v0.2）を基にしています。提案と違う判断をした箇所は §7 に理由つきで書きます。

---

## 1. 範囲

### 1.1 この仕様に含むもの

- `conversation_participants` テーブルと、`conversations.card_id` の廃止
- `conversations.owner_id`（参加者が 0 人でも持ち主が分かるようにする）
- 参加者の取得・一括更新の API
- 参加者がいない会話（未割当）の一覧
- 名刺を削除したときの会話の残し方
- 参加者が複数いる会話でのお礼メールの宛先指定

### 1.2 この仕様に含まないもの

| 項目 | 扱い |
|---|---|
| 同じ人物の名刺をまとめる | [people.md](./people.md)（#66。人物の統合・解除はそちらだけで行う） |
| 再送キー（同じ登録の送り直し） | #68 |
| 名刺なしで会話を新規作成する（`POST /conversations`） | #69 |
| 録音を複数ファイルで持つ | #69 |
| 参加者に閲覧権限を与える（社内共有） | #74 |
| 参加者での絞り込み検索 | #72 |

---

## 2. データ

### 2.1 新しいテーブル

テーブルは `conversation_participants`、モデルは `app/models/conversation_participant.py` の `ConversationParticipant`。

| 列 | 型 | NULL | 備考 |
|---|---|---|---|
| `conversation_id` | integer | 不可 | `conversations.id` への外部キー。`ON DELETE CASCADE` |
| `card_id` | integer | 不可 | `cards.id` への外部キー。`ON DELETE CASCADE`。インデックスあり |
| `created_at` | timestamptz | 不可 | 参加者に加えた日時。DB が入れる |

- **PART-01** 主キーは `(conversation_id, card_id)` の複合主キーとする。同じ名刺を同じ会話に 2 回参加させられない。
- **PART-02** 両方の外部キーを `ON DELETE CASCADE` にする。会話を削除すれば参加関係も消え、名刺を削除すればその名刺の参加関係だけが消える（会話は残る。`PART-12`）。
- **PART-03** `card_id` に単独のインデックスを張る。「この名刺が参加する会話」（`GET /cards/{card_id}/conversations`）を引くため、複合主キーの先頭（`conversation_id`）だけでは足りない。
- **PART-04** 更新する列を持たないため `updated_at` は持たない（[tags.md](./tags.md) の `card_tags` と同じ）。

### 2.2 `conversations` の変更

| 列 | 変更 |
|---|---|
| `card_id` | **削除する** |
| `owner_id` | **追加する**（integer、NOT NULL、`users.id` への外部キー、`ON DELETE CASCADE`、インデックスあり） |

- **PART-05** `conversations.card_id` の列を削除する。どの名刺が参加しているかは `conversation_participants` だけが持つ。会話と名刺を 1 対多で持ったまま参加者の表を足すと、「名刺 1 枚ぶんだけ 2 か所に書く」ことになり、食い違う。
- **PART-06** `conversations.owner_id` を追加し、NOT NULL とする。参加者が 0 人になりうる（`PART-13`）ため、名刺をたどって持ち主を決める今の方法（[conversations.md](./conversations.md) `CONV-03`）では持ち主が分からなくなる。
- **PART-07** 参加者に加えられる名刺は、その会話と同じ持ち主のものに限る。DB の制約では表せないため、API（`PART-22`）で確かめる。
- **PART-08** 会話の持ち主は後から変わらない。名刺の所属（人物）が変わっても `owner_id` は変えない。

### 2.3 移行（マイグレーション）

- **PART-09** 既存のデータを次の順で移す。
  1. `conversation_participants` を作る。
  2. `conversations.owner_id` を NULL 可で足し、`cards.owner_id`（現在の `card_id` の名刺の持ち主）で埋め、NOT NULL にする。
  3. 既存の会話 1 件につき `conversation_participants` に 1 行（現在の `card_id`）を入れる。
  4. `conversations.card_id` の外部キー・インデックス・列を落とす。
- **PART-10** 会話記録の `id`・録音・文字起こし・要約・メモ・タグ・課題は移行で変えない。
- **PART-11** `downgrade` では `card_id` を NULL 可で戻し、**参加者のうちいちばん小さい名刺 ID** を入れてから NOT NULL にする。参加者が 0 人の会話はこの形では表せないため、`downgrade` で削除する（この仕様を適用したあとに作られた会話だけが対象になりうる）。

---

## 3. 参加者の扱い

- **PART-12** 名刺を削除しても、その名刺が参加していた会話・録音・要約・メモ・タグは削除しない。消えるのはその名刺の参加関係だけとする（[conversations.md](./conversations.md) `CONV-05` を改める）。
- **PART-13** 参加者が 0 人の会話（未割当）を許す。相手の名刺を消したあとも「何を話したか」は残る。
- **PART-14** 参加者を入れ替えても、会話 ID・録音・文字起こし・要約・メモ・タグは変わらない。実体を複製しない。
- **PART-15** 「この名刺の会話」（名刺の詳細・一覧・最終会話日・検索・自動タグ・課題のグループ分け）は、すべて参加関係で決める。
- **PART-16** `Conversation.participants`（参加している名刺）と `Card.conversations`（参加している会話）で互いにたどれる。どちらも読み取り専用の関係とし、付け外しは `conversation_participants` への SQL で行う（[tags.md](./tags.md) と同じ）。
- **PART-17** `Conversation.participants` は名刺 ID の昇順に並べる。
- **PART-18** `Card.conversations` の並びは変えない（`met_at` の降順、同じ値なら `id` の降順。`CONV-08`）。

---

## 4. API

ログインが必須で、ログイン中のユーザーの会話と名刺だけを扱う。

| メソッド | パス | 役割 |
|---|---|---|
| GET | `/conversations/{conversation_id}/participants` | 参加者の取得 |
| PUT | `/conversations/{conversation_id}/participants` | 参加者の一括更新 |
| GET | `/conversations?unassigned=true` | 参加者がいない会話の一覧 |
| DELETE | `/cards/{card_id}` | （既存）参加者が 0 人になる会話があるときの扱いを足す |
| POST | `/conversations/{conversation_id}/draft-message` | （既存）宛先の名刺の指定を足す |

- **PART-19** すべてログインを必須とし、未ログイン・トークンが不正なら 401 を返す（`CONV-11` と同じ）。
- **PART-20** 会話がログイン中のユーザーのものでない場合は、存在しない場合と同じ 404 を返す（`CONV-13` と同じ本文）。持ち主の判定は `conversations.owner_id` で行う。

### 4.1 参加者の取得（`GET /conversations/{conversation_id}/participants`）

- **PART-21** 200 と `{"conversation_id": <id>, "card_ids": [<名刺 ID の昇順>]}` を返す。参加者が 0 人なら `card_ids` は空の配列とする。

### 4.2 参加者の一括更新（`PUT /conversations/{conversation_id}/participants`）

入力（`ParticipantsUpdate`）は次の 3 項目とし、定義にない項目は拒否する（`extra="forbid"`）。

| 項目 | 必須 | 内容 |
|---|---|---|
| `expected_card_ids` | 必須 | クライアントが把握している現在の参加者（順序は無視する） |
| `card_ids` | 必須 | 更新後の参加者。空の配列は「参加者なしにする」 |
| `keep_unassigned` | 省略可（既定 `false`） | `card_ids` が空のときに必要な確認 |

- **PART-22** 成功時は 200 を返し、本文に更新後の会話（`ConversationRead`）を入れる。追加と削除を 1 回の操作でまとめて反映し、途中の状態を残さない。
- **PART-23** 配列の比較は順序を無視する。同じ名刺 ID を 2 回含む配列は 422 とする。
- **PART-24** `card_ids` に、存在しない名刺・他のユーザーの名刺が 1 つでも含まれていれば 404 を返し、何も変更しない。確かめたあとに別の端末がその名刺を削除した場合も、外部キー違反を 500 にせず同じ 404 とする。
- **PART-25** DB の現在の参加者が `expected_card_ids` と一致しない場合は 409 を返し、何も変更しない。本文は `{"detail": "会話の参加者が変更されています"}` とする。
- **PART-26** `card_ids` が空で `keep_unassigned` が `true` でない場合は 422 を返す。「最後の 1 人を外す」は押し間違いが起きやすいため、明示的な確認を求める。
- **PART-27** 判定の順番は ① 会話（404）→ ② 本文の形（422）→ ③ 名刺の持ち主（404）→ ④ `expected_card_ids` の照合（409）とする。
- **PART-28** 同じ会話の参加者を同時に更新しても、片方の変更が黙って消えないようにする。会話の行を `FOR NO KEY UPDATE` でロックしてから照合する（[people.md](./people.md) `PSN-36` と同じ考え方）。入力は型を厳しく扱い、数字に見える文字列（`"7"`）は 422 とする（[people.md](./people.md) `PSN-28` と同じ）。

### 4.3 未割当の一覧（`GET /conversations?unassigned=true`）

- **PART-29** 参加者が 0 人の会話を `met_at` の降順（同じ値なら `id` の降順）で返す。形は `ConversationSummaryRead`（文字起こしなし。`CONV-27`）とする。
- **PART-30** `unassigned` は省略可とし、`true` 以外（省略・`false`）では 422 を返す。参加者がいる会話まで含む「全件の一覧」は、件数に上限が無く、今は必要とする画面も無いため作らない。

### 4.4 名刺の削除（`DELETE /cards/{card_id}`）

| 問い合わせ | 結果 |
|---|---|
| 削除しても、すべての会話に他の参加者が残る | 204。名刺とその参加関係だけを消す |
| 参加者が 0 人になる会話がある | 409。名刺も会話も変更しない |
| `?keep_unassigned=true` を付けた | 204。参加者が 0 人になる会話は、未割当のまま残す |

- **PART-31** 409 の本文は `{"code": "last_participant", "detail": "参加者のいない会話として残しますか", "conversation_ids": [<会話 ID の昇順>]}` とする。どの会話が未割当になるかを画面に出せるようにする。
- **PART-32** 名刺の削除で会話を削除しない。名刺の画像・名刺に付けたメモ・名刺のタグは、これまでどおり名刺と一緒に消える（[cards.md](./cards.md)）。
- **PART-33** 名刺の削除と参加関係の削除、人物が空になったときの削除（[people.md](./people.md) `PSN-42`）は 1 つのトランザクションで行う。未割当になる会話を数える前に、その名刺が参加している会話の行を `FOR NO KEY UPDATE` でロックする（`PART-28` と同じロックなので、数えてから削除するまでの間に参加者を減らされない）。

### 4.5 会話の出力

- **PART-34** `ConversationSummaryRead` と `ConversationRead` に `participant_card_ids: int[]`（名刺 ID の昇順。参加者が 0 人なら空の配列）を足す。
- **PART-35** 既存の `card_id` は残し、**参加者のうちいちばん小さい名刺 ID** を入れる。参加者が 0 人なら `null` とする。旧いアプリが単一の名刺 ID を前提にしているため、読み取りの互換を保つ（`CONV-15` を改める）。
- **PART-36** 名刺の下の一覧（`GET /cards/{card_id}/conversations`）と、名刺の詳細・人物の詳細に入る会話では、`card_id` を**その名刺の ID** とする。どの名刺の文脈で読んでいるかが分かるようにする。
- **PART-37** `card_id` は入力には含めない（`CONV-14` と同じ）。

### 4.6 会話の追加（`POST /cards/{card_id}/conversations`）

- **PART-38** URL の名刺 1 枚を参加者にして会話を作る。`owner_id` はその名刺の持ち主とする。複数の参加者をまとめて指定する作り方は #69 で足す。

### 4.7 お礼メールの文面（`POST /conversations/{conversation_id}/draft-message`）

- **PART-39** 入力に `recipient_card_id`（省略可）を足す。参加者が 2 人以上いる場合は必須とし、省略したら 422 を返す。どの相手宛かはサーバーが決めない。
- **PART-40** 参加者が 1 人のときは省略でき、その名刺を宛先とする。
- **PART-41** `recipient_card_id` がその会話の参加者でない場合は 404 を返す。
- **PART-42** 参加者が 0 人の会話では 409 を返す。宛先が決められないため。

---

## 5. 既存の問い合わせへの影響

`conversations.card_id` が無くなるため、「名刺と会話のつながり」を使っている次の処理は `conversation_participants` を経由するように変える（`PART-15`）。

| 場所 | 変えるもの |
|---|---|
| `app/crud/card.py` | 最終会話日（`last_met_at`）、名刺の検索条件、意味検索（`search`）の結合 |
| `app/crud/conversation.py` | 名刺の下の一覧、持ち主の確認 |
| `app/crud/tag.py` | 会話のタグを付けるときの持ち主（`conversation.owner_id` を使う） |
| `app/crud/pain_point_cluster.py` | 課題を出した名刺の数え方（参加者が複数なら複数枚に数える） |
| `app/workers/tasks/classify.py` | 推定したタグを付ける相手の名刺（参加者全員に付ける） |
| `app/workers/tasks/embeddings.py` | 持ち主の取得（`conversation.owner_id`） |
| `app/workers/tasks/clusters.py` | 課題と名刺の結合 |

- **PART-43** 自動で推定したタグ（#29）は、その会話の**参加者全員**の名刺に付ける。会話の内容はその場にいた全員に関係するため。
- **PART-44** 課題のグループ分け（#32）で「何枚の名刺に出た課題か」を数えるときは、参加者ごとに 1 枚と数える。

---

## 6. テスト

本物の PostgreSQL に接続して確認する（モックしない）。

| ファイル | 対象 |
|---|---|
| `tests/test_conversation_participants.py` | 参加者の取得・一括更新 |
| `tests/test_card_delete_participants.py` | 名刺の削除と未割当の会話 |
| `tests/test_participants_concurrency.py` | 別の接続からの更新と照合 |
| `tests/test_conversation_participants.py`（出力の節） | `participant_card_ids`・互換の `card_id` |

| ID | 確認すること | 要件 |
|---|---|---|
| T-01 | 2 枚の名刺を参加者にすると、どちらの名刺の一覧からも同じ会話 ID が開ける | PART-15 |
| T-02 | 参加者の取得が名刺 ID の昇順で返る | PART-21 |
| T-03 | 1 回の `PUT` で追加と削除がまとまって反映される（7,15 → 7,23） | PART-22 |
| T-04 | 配列の順序が違っても `expected_card_ids` の照合が通る | PART-23 |
| T-05 | 重複した名刺 ID は 422 | PART-23 |
| T-06 | 他のユーザーの名刺を混ぜると 404 で、1 件も変わらない | PART-24 |
| T-07 | 古い `expected_card_ids` では 409 で、1 件も変わらない | PART-25 |
| T-08 | `card_ids: []` を `keep_unassigned` なしで送ると 422 | PART-26 |
| T-09 | `keep_unassigned: true` なら 200 で、未割当の一覧から開ける | PART-26, PART-29 |
| T-10 | 参加者を入れ替えても会話 ID・録音・要約・メモ・タグが変わらない | PART-14 |
| T-11 | 参加者を外した名刺の一覧からは消える | PART-15 |
| T-12 | 参加者が 0 人になる会話があると、名刺の削除は 409 で `conversation_ids` を返す | PART-31 |
| T-13 | `?keep_unassigned=true` なら 204 で、会話は未割当として残る | PART-31 |
| T-14 | 他の参加者が残る会話しかなければ、名刺の削除は 204 で会話も残る | PART-12 |
| T-15 | 名刺を削除しても、その名刺の参加関係だけが消える（生の SQL でも） | PART-02 |
| T-16 | 会話を削除すると参加関係も消える | PART-02 |
| T-17 | 出力に `participant_card_ids` が入る（昇順） | PART-34 |
| T-18 | `card_id` が最小の参加名刺 ID になり、未割当では `null` | PART-35 |
| T-19 | 名刺の下の一覧では `card_id` がその名刺の ID になる | PART-36 |
| T-20 | 参加者が 2 人なら `recipient_card_id` の省略は 422、参加者でない名刺は 404 | PART-39, PART-41 |
| T-21 | 参加者が 1 人なら `recipient_card_id` を省略できる | PART-40 |
| T-22 | 未ログインは 401（取得・更新の両方） | PART-19 |
| T-23 | 他のユーザーの会話は 404（取得・更新の両方） | PART-20 |
| T-24 | （手動確認）移行で、既存の会話 1 件につき参加者 1 行と `owner_id` が入り、会話 ID が変わらない。`downgrade` で最小の参加名刺 ID が戻る | PART-09〜PART-11 |
| T-25 | 別の接続が先に参加者を変えていると、古い集合での更新は 409 になる（読み込み済みの値で照合しない） | PART-28 |
| T-26 | 自動で推定したタグが参加者全員の名刺に付く | PART-43 |
| T-27 | 数字に見える文字列の名刺 ID は 422 | PART-28 |
| T-28 | 持ち主を確かめたあとに名刺が消えていても 500 にならず 404 で、1 件も変わらない | PART-24 |
| T-29 | 参加者を変える途中で会話が消えていても 500 にならない | PART-20 |

---

## 7. 提案と違う判断

| 提案（`67-participants.md` v0.2） | この仕様 | 理由 |
|---|---|---|
| 「会話単体の応答では互換用に最小の参加名刺 ID」 | 同じ（`PART-35`） | — |
| `GET /conversations?unassigned=true` | `unassigned=true` 以外は 422（`PART-30`） | 参加者がいる会話まで含む全件の一覧は件数に上限が無く、使う画面も無い。必要になってから足す |
| 旧データは「現在の名刺を最初の参加者とし、会話に所有者を保持してから制約を切り替える」 | 同じ（`PART-09`） | — |
| 最後の参加者を外すときの確認 | `keep_unassigned` を本文に入れる（`PART-26`）。名刺の削除では問い合わせ文字列（`PART-31`） | 本文がある `PUT` では本文に、本文を持たない `DELETE` では問い合わせ文字列に置く |

---

## 8. 変更履歴

| 日付 | 内容 |
|---|---|
| 2026-12-20 | 初版（#67） |
| 2026-12-20 | セルフレビューを受けて、確認後に名刺が消えた場合の 404（`PART-24`）、入力の厳密な型（`PART-28`）、未割当を数える前のロック（`PART-33`）を追記し、T-27〜T-29 を足した（#67） |
