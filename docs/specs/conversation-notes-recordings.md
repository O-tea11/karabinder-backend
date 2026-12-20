# 仕様: 会話ごとのメモと複数の録音

| 項目 | 内容 |
|---|---|
| 対象 Issue | #69 |
| 状態 | 作業中 |
| 作成日 | 2026-12-20 |
| 関連 | 学習ドキュメント [29-conversation-notes-recordings.md](../29-conversation-notes-recordings.md)（方式を選んだ理由）、[conversations.md](./conversations.md)、[conversation-audio.md](./conversation-audio.md)（単一の録音）、[notes.md](./notes.md)（名刺のメモ）、[conversation-participants.md](./conversation-participants.md)（#67）、[idempotency.md](./idempotency.md)（#68）、[transcription.md](./transcription.md)、#70（処理状況） |

この仕様は、実装・テスト・レビューの基準です。方式の選定理由は学習ドキュメントに書き、ここには書きません。
表記（必須・推奨、要件 ID）は [specs/README.md](./README.md) に従います。

フロントからの提案（2026-12-20 受領、`69-notes-recordings.md` v0.2）を基にしています。提案と違う判断をした箇所は §8 に理由つきで書きます。

---

## 1. 範囲

### 1.1 この仕様に含むもの

- 会話ごとのメモ（`conversations.note`）
- 名刺がなくても会話を作れるようにする（`POST /conversations`）
- 未割当の会話の一覧のページ分け
- 録音を 1 本ずつ、複数本ひもづけられるようにする（`recordings`）
- 全部そろったときに文字起こしを始める

### 1.2 この仕様に含まないもの

| 項目 | 扱い |
|---|---|
| 処理状況の表示・工程ごとの再試行 | #70 |
| 参加者の付け外し | [conversation-participants.md](./conversation-participants.md)（#67） |
| 録音予定数（`recording_count`）の変更 | この版では行わない（`REC-14`） |
| 端末側で録音を結合して送る | 行わない（`REC-10`） |
| 名刺のメモ（`/cards/{card_id}/notes`） | [notes.md](./notes.md)。変更しない |

### 1.3 作業の分割

Issue #69 は内容が 2 つあるため、2 つの PR に分けて進める（Issue のメモに従う）。

| PR | 範囲 | 要件 |
|---|---|---|
| 1 本目 | 会話ごとのメモ、名刺なしの会話の作成、未割当一覧のページ分け | `REC-01`〜`REC-08`、`REC-20`〜`REC-29` |
| 2 本目 | 複数の録音、全部そろったときの文字起こし | `REC-09`〜`REC-19`、`REC-30`〜`REC-39` |

---

## 2. 会話ごとのメモ

| 列 | 型 | NULL | 備考 |
|---|---|---|---|
| `conversations.note` | text | 可 | 利用者が手で書くメモ。1 会話に 1 件 |

- **REC-01** メモは会話記録の列（`note`）として持つ。名刺のメモ（`notes` テーブル）とは別物で、互いに影響しない。
- **REC-02** 1 つの会話に対して 1 件とする。複数件を並べる必要が出たら、そのときにテーブルへ分ける。
- **REC-03** 文字数の上限は設けない（`text`）。理由は `transcript` と同じ（[conversations.md](./conversations.md) `CONV-02`）。
- **REC-04** AI が作る要約（`summary`）・文字起こし（`transcript`）と混ぜない。再生成でメモを書き換えない。
- **REC-05** 入出力の項目名は `note` とする。`ConversationCreate`・`ConversationUpdate`・`ConversationRead`・`ConversationSummaryRead` のすべてに入れる。
- **REC-06** `PATCH /conversations/{id}` で、`note` に `null` を送ると消える。項目を省略した場合は変えない（[conversations.md](./conversations.md) `CONV-21` と同じ）。
- **REC-07** 空文字と空白だけの文字列は、`null`（メモ無し）として扱う。画面の初期値のまま送られた「空のメモ」を、内容として保存しない。
- **REC-08** メモを消すと会話の中身が何も無くなる場合（参加者が 0 人、録音も予定も 0 本、文字起こしも要約も無い）は 409 を返し、消さない。開いても何も無い会話を残さないため。
  - 判定は「この更新を適用したあとの値」で行う。同じ `PATCH` で文字起こしを足しながらメモを消す場合は、消してよい（セルフレビューで気づいた）。

---

## 3. 名刺なしの会話の作成

- **REC-20** `POST /conversations` を追加する。本文は次のとおり。

| 項目 | 必須 | 内容 |
|---|---|---|
| `met_at` | 必須 | 会った日時（タイムゾーン必須） |
| `participant_card_ids` | 省略可（既定は空） | 参加する名刺の ID（集合として扱う） |
| `note` | 省略可 | 会話ごとのメモ |
| `event_name` | 省略可 | イベント名 |
| `recording_count` | 省略可（既定は 0） | これから送る録音の本数 |

- **REC-21** `Idempotency-Key` ヘッダーを**必須**とする（[idempotency.md](./idempotency.md) `IDEM-03`）。無い・UUID でない場合は 422 を返す。
- **REC-22** `participant_card_ids`・空白でない `note`・`transcript`・`summary`・1 以上の `recording_count` の**いずれか 1 つ以上**が必要とする。すべて空なら 422 を返す。何も無い会話を作らせないため。
  - `transcript` と `summary` を含めるのは、メモを消すときの判定（`REC-08`）と基準をそろえるため（セルフレビューで気づいた）。入力スキーマはこの 2 つを受け付けるので、作成のときだけ数えないと「文字起こしだけでは作れないのに、できてしまえば残せる」という齟齬になる。
- **REC-23** `participant_card_ids` に、存在しない名刺・他のユーザーの名刺が 1 つでも含まれていれば 404 を返し、会話を作らない（`PART-24` と同じ）。確かめたあとに別の端末がその名刺を削除した場合も、外部キー違反を 500 にせず同じ 404 とする。
- **REC-24** 重複した名刺 ID は 422 を返す（`PART-23` と同じ）。
- **REC-25** 成功時は 201 を返し、本文に作成された会話（`ConversationRead`）を入れる。
- **REC-26** 会話の持ち主はログイン中のユーザーとする（`PART-06`）。参加者が 0 人でも持ち主は決まる。
- **REC-27** 既存の `POST /cards/{card_id}/conversations` は変えない。名刺 1 枚だけが参加する会話を作る近道として残す（`PART-38`）。
- **REC-28** 未割当の一覧（`GET /conversations?unassigned=true`）に `limit`（1〜100、既定 50）と `offset`（0 以上、既定 0）を足す。名刺の一覧（[cards.md](./cards.md)）と同じ形にする。
- **REC-29** 並び順は `met_at` の降順（同じ値なら `id` の降順）のままとする（`PART-29`）。

---

## 4. 複数の録音

テーブルは `recordings`、モデルは `app/models/recording.py` の `Recording`。

| 列 | 型 | NULL | 備考 |
|---|---|---|---|
| `id` | integer | 不可 | 主キー |
| `conversation_id` | integer | 不可 | `conversations.id` への外部キー。`ON DELETE CASCADE`。インデックスあり |
| `position` | integer | 不可 | 何本目か（1 から始まる） |
| `audio_key` | varchar(1024) | 不可 | ストレージ上のキー |
| `content_type` | varchar(64) | 不可 | 保存したときに判定した種類 |
| `created_at` | timestamptz | 不可 | 受け取った日時 |

- **REC-09** `(conversation_id, position)` に一意制約を付ける。同じ位置に 2 本入らないようにする。
- **REC-10** 録音は端末で結合させず、1 本ずつ受け取る。結合すると、途中で失敗したときに全体を送り直すことになる。
- **REC-11** ストレージ上のキーは `conversations/{conversation_id}/recordings/{position}` とする。位置ごとに決まるので、同じ位置への再送は同じ場所を上書きする。
- **REC-12** `conversations.recording_count`（integer、NOT NULL、既定 0）に、これから届く本数を持つ。入力で受け付けるのは **0〜20** とし、21 以上は 422 を返す（セルフレビューで追記）。上限を設けるのは、大きな数を送られると「そろう」が永遠に来ない会話ができるため。
- **REC-13** `recording_count` が 0 の会話は「旧方式」とみなし、`conversations.audio_key`（[conversation-audio.md](./conversation-audio.md)）を使う。
- **REC-14** `recording_count` は作成時に決め、この版では変更しない。
- **REC-30** `POST /conversations/{conversation_id}/recordings` を追加する。`multipart/form-data` で `position` と `file` を受け取り、201 と `RecordingRead`（`id`・`position`・`audio_url`）を返す。
- **REC-31** `Idempotency-Key` を**必須**とする（`IDEM-03`）。
- **REC-32** 大きさ・形式の確認は 1 本ごとに行う（上限 50 MB、m4a・mp3・WAV。`AUD-07`〜`AUD-11` と同じ）。
- **REC-33** `position` が 1 〜 `recording_count` の範囲外なら 422 を返す。
- **REC-34** すでに埋まっている位置へ、別のキーで送られた場合は 409 を返す。同じキーの再送は初回の録音 ID を返す（`IDEM-16`）。
  - 409 のときは、先に入っている録音の音声を**変えない**。そのため、位置を押さえる（行を作る）のはストレージへ保存する**前**とする（セルフレビューで気づいた。逆だと、拒否しながら同じキーの場所を上書きしてしまう）。
  - 位置が使えるかどうかは一意制約で判断する。「確かめてから入れる」書き方だと、同時に送られたときに片方が一意制約の違反で 500 になる。
- **REC-35** `recording_count` が 0 の会話（旧方式）への録音の登録は 409 を返す。
- **REC-36** 逆に、`recording_count` が 1 以上の会話への旧 `POST /conversations/{id}/audio` は 409 を返す。上書きを防ぐため。
- **REC-37** `GET /conversations/{conversation_id}/recordings/{recording_id}` で音声を返す。持ち主と、その会話の録音であることを確かめる。ヘッダーは `AUD-12` と同じ。
- **REC-38** 会話の出力に `recording_count` と `recordings`（`position` の昇順）を入れる。旧方式では `recording_count: 0`・`recordings: []` とし、`audio_url` を返す。新方式では `audio_url` を `null` とする。
- **REC-39** 位置が全部埋まったときに、文字起こしのジョブを**一度だけ**積む。位置の順に文字起こしをつなぎ、会話全体を要約する（[transcription.md](./transcription.md)・[summary.md](./summary.md)）。

---

## 5. テスト

本物の PostgreSQL・RustFS に接続して確認する（モックしない）。

| ファイル | 対象 |
|---|---|
| `tests/test_conversation_note.py` | 会話ごとのメモ、名刺なしの作成、未割当一覧のページ分け |
| `tests/test_conversation_recordings.py` | 複数の録音・取得・文字起こしの開始 |

| ID | 確認すること | 要件 |
|---|---|---|
| T-01 | メモだけで会話を作れる（名刺・録音なし） | REC-20, REC-22 |
| T-02 | 作った会話は未割当の一覧から開ける | REC-26 |
| T-03 | `met_at` だけ（他が全部空）は 422 | REC-22 |
| T-04 | `Idempotency-Key` が無ければ 422 | REC-21 |
| T-05 | 同じキーで送り直すと、同じ会話 ID が返る | REC-21 |
| T-06 | 参加名刺を指定して作れる。他のユーザーの名刺は 404 | REC-23 |
| T-07 | 重複した名刺 ID は 422 | REC-24 |
| T-08 | メモを編集できる。`null` で消える | REC-06 |
| T-09 | 空白だけのメモは `null` として扱われる | REC-07 |
| T-10 | メモを消すと何も無くなる会話は 409（消えない） | REC-08 |
| T-11 | 会話のメモは名刺のメモに影響しない（逆も） | REC-01 |
| T-12 | メモは一覧（`ConversationSummaryRead`）にも入る | REC-05 |
| T-13 | 未割当の一覧に `limit` と `offset` が効く。範囲外は 422 | REC-28 |
| T-14 | 要約の再生成でメモが変わらない | REC-04 |
| T-15 | 文字起こしだけでも会話を作れる（作成と削除で「中身」の基準がそろう） | REC-22 |
| T-16 | 同じ `PATCH` で文字起こしを足しながらメモを消せる | REC-08 |
| T-17 | 持ち主を確かめたあとに名刺が消えても 500 にならず 404（会話も作らない） | REC-23 |

### 2 本目の PR（複数の録音）

| ID | 確認すること | 要件 |
|---|---|---|
| T-18 | 2 本目を先に送っても、位置の順に並ぶ | REC-38 |
| T-19 | 録音 1 本ずつを取得できる（ヘッダーは `AUD-12` と同じ） | REC-37 |
| T-20 | 別の会話の録音 ID は 404 | REC-37 |
| T-21 | 他のユーザーからは録音も会話も見えない（404） | REC-37 |
| T-22 | 位置が 1〜予定数の範囲外は 422 | REC-33 |
| T-23 | 埋まっている位置へ別のキーで送ると 409（先の録音は残る） | REC-34 |
| T-24 | 同じキーの再送は、初回の録音 ID を返す（増えない） | REC-34 |
| T-25 | `Idempotency-Key` が無ければ 422 | REC-31 |
| T-26 | 旧方式の会話（`recording_count` が 0）への登録は 409 | REC-35 |
| T-27 | 新方式の会話への旧 `POST /audio` は 409 | REC-36 |
| T-28 | 形式・空ファイルの確認が 1 本ごとに効く（415・422） | REC-32 |
| T-29 | 全部そろったときに 1 回だけ文字起こしを積む | REC-39 |
| T-30 | 文字起こしが位置の順につながる | REC-39 |
| T-31 | そろう前にジョブが動いても、途中までの原文を保存しない | REC-39 |
| T-32 | 409 のあとも、先に入っている録音の音声と形式が変わらない | REC-34 |
| T-33 | `recording_count` が 21 以上は 422 | REC-12 |
| T-34 | 保存先に繋がらないときは、押さえた行を残さない（位置を送り直せる） | REC-34 |

---

## 6. 提案と違う判断

| 提案（`69-notes-recordings.md` v0.2） | この仕様 | 理由 |
|---|---|---|
| メモと複数録音を 1 つにまとめて実装 | 2 つの PR に分ける（§1.3） | Issue のメモが「着手時に分割してもよい」としている。録音は `conversation-audio.md` の変更も伴うため、メモの変更と混ぜると差分が読みにくい |
| 「最後の内容までなくなる消去は 409」 | 同じ（`REC-08`）。判定には参加者・録音・文字起こし・要約も含める | 「何も無い会話」を残さないのが目的なので、メモ以外の中身があれば消してよい |
| 空のメモの扱いは明記なし | 空文字・空白だけは `null` として扱う（`REC-07`） | 画面の初期値のまま送られたメモを内容として保存すると、`REC-08` の判定が「中身がある」側に倒れる |
| `recording_count` は作成時に確定 | 同じ（`REC-14`） | — |

---

## 7. 変更履歴

| 日付 | 内容 |
|---|---|
| 2026-12-20 | 初版（#69） |
| 2026-12-20 | 2 本目の PR（複数の録音）を実装し、T-18〜T-31 を追加（#69） |
| 2026-12-20 | セルフレビューを受けて `REC-12`（上限 20）・`REC-34`（保存より先に位置を押さえる／一意制約で判断する）を追記し、T-32〜T-34 を足した（#69） |
| 2026-12-20 | セルフレビューを受けて `REC-08`（更新後の値で判定）・`REC-22`（文字起こしと要約も中身に数える）・`REC-23`（確認後に名刺が消えた場合も 404）を追記し、T-15〜T-17 を足した（#69 の 1 本目） |
