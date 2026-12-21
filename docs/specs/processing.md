# 仕様: AI 処理の進捗と再実行

| 項目 | 内容 |
|---|---|
| 対象 Issue | #70 |
| 状態 | 作業中 |
| 作成日 | 2026-12-20 |
| 関連 | 学習ドキュメント [30-processing-status.md](../30-processing-status.md)（方式を選んだ理由）、[transcription.md](./transcription.md)（#25）、[summary.md](./summary.md)（#26）、[pain-points.md](./pain-points.md)（#27）、[auto-tagging.md](./auto-tagging.md)（#29）、[card-ocr.md](./card-ocr.md)（#24）、[conversation-notes-recordings.md](./conversation-notes-recordings.md)（#69）、[idempotency.md](./idempotency.md)（#68）、[jobs.md](./jobs.md)（ジョブの状態） |

この仕様は、実装・テスト・レビューの基準です。方式の選定理由は学習ドキュメントに書き、ここには書きません。
表記（必須・推奨、要件 ID）は [specs/README.md](./README.md) に従います。

フロントからの提案（2026-12-20 受領、`70-processing.md` v0.2）を基にしています。提案と違う判断をした箇所は §7 に理由つきで書きます。

---

## 1. 範囲

### 1.1 この仕様に含むもの

- 会話ごとの工程（文字起こし・要約・課題抽出・業界とタグの推定）の状態
- 状態を保存するテーブルと、ジョブからの更新
- `GET /conversations/{conversation_id}/processing`
- 失敗した工程からの再実行（`POST /conversations/{conversation_id}/processing/retry`）
- OCR の再試行（`POST /cards/{card_id}/ocr/retry`）

### 1.2 この仕様に含まないもの

| 項目 | 扱い |
|---|---|
| ジョブ 1 件の状態照会（`GET /jobs/{job_id}`） | [jobs.md](./jobs.md)。変更しない |
| OCR の状態取得（`GET /cards/{card_id}/ocr`） | [card-ocr.md](./card-ocr.md)。変更しない |
| 進捗の通知（プッシュ・WebSocket） | 行わない。端末が必要なときに取得する |
| 工程の取り消し（実行中のジョブを止める） | 行わない |

### 1.3 作業の分割

#69 と同じく 2 つの PR に分ける。

| PR | 範囲 | 要件 |
|---|---|---|
| 1 本目 | 状態の保存と `GET .../processing` | `PROC-01`〜`PROC-29` |
| 2 本目 | 再実行（会話の工程・OCR） | `PROC-30`〜`PROC-49` |

---

## 2. 工程

- **PROC-01** 工程は次の 4 つとし、API では英小文字の識別子で表す。

| 識別子 | 内容 | 前の工程 |
|---|---|---|
| `transcription` | 文字起こし（#25） | （録音） |
| `summary` | 要約（#26） | `transcription` |
| `pain_points` | 課題の抽出（#27） | `summary` |
| `classification` | 業界とタグの推定（#29） | `summary` |

- **PROC-02** `pain_points` と `classification` は互いに独立とする。片方が失敗しても、もう片方は進む。

---

## 3. データ

テーブルは `processing_steps`、モデルは `app/models/processing_step.py` の `ProcessingStep`。

| 列 | 型 | NULL | 備考 |
|---|---|---|---|
| `conversation_id` | integer | 不可 | `conversations.id` への外部キー。`ON DELETE CASCADE` |
| `step` | varchar(20) | 不可 | `PROC-01` の識別子 |
| `status` | varchar(16) | 不可 | `queued` / `running` / `done` / `failed` |
| `attempt` | integer | 不可 | 試行番号。最初の受け付けで 1 |
| `job_id` | varchar(64) | 可 | 受け付けたジョブの ID（調査用） |
| `updated_at` | timestamptz | 不可 | 最後に状態が変わった日時 |
| `created_at` | timestamptz | 不可 | 最初に受け付けた日時 |

- **PROC-03** 主キーは `(conversation_id, step)` の複合主キーとする。1 つの会話の 1 工程につき 1 行。
- **PROC-04** 保存するのは `queued` / `running` / `done` / `failed` の 4 つだけとする。`blocked`（前の工程や録音の待ち）と `skipped`（対象外）は**保存せず、読むときに決める**（`PROC-20`）。前の工程の状態や録音の到着は他の場所が持っているので、二重に持つと食い違う。
- **PROC-05** 失敗の理由（例外の内容）は保存しない。利用者に見せるものではなく、調査にはログを使う（[jobs.md](./jobs.md) `JOB-11` と同じ方針）。
- **PROC-06** 行が無い工程は「まだ受け付けていない」を表す。`attempt` は 0 として返す。

---

## 4. 状態の更新

- **PROC-10** ジョブを積むときに、その工程を `queued`・`attempt` を 1 つ増やして記録する。
- **PROC-11** ジョブが動き始めたら `running`、保存できたら `done`、例外で終わったら `failed` にする。
  - 録音を録り直したときは、後ろの工程（`summary`・`pain_points`・`classification`）の記録を消す。録り直しで `transcript` と `summary` は空に戻る（`AUD-04`）ので、残すと「中身が無いのに `done`」になる（セルフレビューで気づいた）。
  - 受け付けを記録したあとにジョブを積めなかった場合は `failed` に戻す。`queued` のままにすると、誰も積んでいないのに「待機中」に見える（`PROC-23` が避けたい状態そのもの）。
- **PROC-12** 更新は、その工程の行だけを対象とする。他の工程の状態を書き換えない。
- **PROC-13** 古い試行の結果で新しい状態を上書きしない。ジョブは自分の `attempt` を持って動き、行の `attempt` と違っていれば書き込まない。
- **PROC-14** 利用者が手で入れた値（`PATCH /conversations/{id}` の `transcript`・`summary`）では状態を変えない。手入力と AI の処理は別物で、状態は「ジョブがどこまで進んだか」を表す。

---

## 5. 取得（`GET /conversations/{conversation_id}/processing`）

- **PROC-20** 応答は次の形とする。

```json
{
  "conversation_id": 46,
  "steps": {
    "transcription": {"status": "done", "attempt": 1, "retryable": false},
    "summary": {"status": "failed", "attempt": 1, "retryable": true},
    "pain_points": {"status": "blocked", "attempt": 0, "retryable": false},
    "classification": {"status": "blocked", "attempt": 0, "retryable": false}
  }
}
```

- **PROC-21** `status` は次の順で決める。

| 条件 | `status` |
|---|---|
| その工程が対象外（`PROC-22`） | `skipped` |
| 保存された状態がある | その値（`queued` / `running` / `done` / `failed`） |
| 前の工程が終わっていない、または録音がそろっていない | `blocked` |
| 材料はあるが、まだ受け付けていない | `queued` 相当ではなく `blocked` とする（`PROC-23`） |

- **PROC-22** 対象外（`skipped`）は次の場合とする。
  - `transcription`: 録音が 1 本も無く（`recording_count` が 0 かつ `audio_key` が無い）、文字起こしも無い。メモだけの会話がこれにあたる。手で入れた文字起こしがある場合は `done` とする（`PROC-24` が優先。実装時に明確化）。
  - `summary`: 文字起こしが無く、これから作られる見込みも無い（`transcription` が `skipped` で、`transcript` も空）。
  - `pain_points` / `classification`: 要約が無く、これから作られる見込みも無い（`summary` が `skipped` で、`summary` も空）。
  - `classification`: 参加名刺が 1 枚も無い（付ける相手がいない）。
- **PROC-23** 材料がそろっているのに受け付けていない工程は `blocked` とする。「待機中」に見せると、利用者は待ち続けてしまう。
- **PROC-24** 手入力で材料が埋まっている場合（`transcript` や `summary` を `PATCH` で入れた）は、その工程を `done` として返す。ジョブは動いていないが、利用者から見れば「できている」ため。
- **PROC-25** `retryable` は「この工程をいま再実行できるか」を表す。`failed` のときだけ `true` とし、`queued` / `running` / `done` / `blocked` / `skipped` では `false` とする。
- **PROC-26** ログインを必須とし、他のユーザーの会話は 404 を返す（`CONV-13` と同じ）。
- **PROC-27** 会話が存在しない場合も 404 とする。
- **PROC-28** 進捗の取得で状態を変えない（取得が副作用を持たない）。
- **PROC-29** 端末は必要なときに取得する。サーバーからの通知は行わない。

---

## 6. 再実行（2 本目の PR）

- **PROC-30** `POST /conversations/{conversation_id}/processing/retry` を追加する。本文は `{"step": "<識別子>", "expected_attempt": <番号>}` とし、`Idempotency-Key` を必須とする。`expected_attempt` は **0 以上**とする（未着手の工程は 0 で返るため。実装時に気づいた）。
- **PROC-31** 成功時は 202 を返し、本文に受け付け直後の全工程（`PROC-20` と同じ形）を入れる。202 は「受け付けた」を表す。同じ `Idempotency-Key` での再送も**同じ形**で返す（会話そのものを返さない。セルフレビューで気づいた）。
- **PROC-32** 次の場合は 409 を返し、何も積まない。
  - `expected_attempt` が現在の `attempt` と違う（他の端末が先に再実行した）
  - その工程が `queued` または `running`（まだ動いている）
  - その工程が `done`（やり直す必要がない）
  - 前の工程が終わっていない（`blocked`）
  - 対象外（`skipped`）
- **PROC-33** ジョブキューに積めない場合は 503 を返し、状態は `failed` のままにする。再受付できるようにするため。
- **PROC-34** 再実行では、前の工程の結果（録音・文字起こし・要約）を作り直さない。
- **PROC-35** 利用者が手で直した値は上書きしない（`SUM-16`・`TRN-17` と同じ）。
- **PROC-40** `POST /cards/{card_id}/ocr/retry` を追加する。本文は無く、`Idempotency-Key` を必須とする。
- **PROC-41** 名刺に画像があり、OCR が `failed` のときだけ受け付ける。画像が無い・処理中・完了済みなら 409 を返す。
- **PROC-42** 成功時は 202 を返し、本文に OCR の状態（`CardOcrRead`）を入れる。同じ `Idempotency-Key` での再送も同じ形で返す（名刺そのものを返さない）。
- **PROC-44** OCR の再試行でジョブキューに接続できない場合は 503 を返す（`PROC-33` と揃える）。202 を返すと、何も動いていないのにクライアントがポーリングを始める。
- **PROC-43** 画像の再送は要らない。保存済みの画像で読み直す。

---

## 7. 提案と違う判断

| 提案（`70-processing.md` v0.2） | この仕様 | 理由 |
|---|---|---|
| 6 つの `status` をサーバーで保持 | `blocked` と `skipped` は保存せず読むときに決める（`PROC-04`） | 前の工程の状態や録音の到着は他の場所が持っている。二重に持つと食い違い、どちらが正かを決める必要が出る |
| 「初版では複数参加者の分類も対象外とします」 | 複数参加者でも分類を行う（対象外は参加者が 0 人のときだけ。`PROC-22`） | #67 で「自動で推定したタグは参加者全員に付ける」（`PART-43`）を実装済みで、そこを変えると会話のタグと名刺のタグの関係まで見直しになる。**フロントと要確認**（個人ごとの根拠が無い推定を避けたい、という提案の意図は理解できるため） |
| `attempt` は工程ごとの試行番号 | 同じ（`PROC-03`） | — |
| 失敗の理由を返す | 返さない（`PROC-05`） | 利用者に見せる文面ではなく、調査はログで行う |

---

## 8. テスト

| ファイル | 対象 |
|---|---|
| `tests/test_processing_status.py` | 状態の保存・取得（1 本目） |
| `tests/test_processing_retry.py` | 再実行（2 本目） |

| ID | 確認すること | 要件 |
|---|---|---|
| T-01 | 録音を送ると `transcription` が `queued` になる | PROC-10 |
| T-02 | ジョブが動くと `running`、終わると `done` になる | PROC-11 |
| T-03 | ジョブが例外で終わると `failed` になり、`retryable` が `true` | PROC-11, PROC-25 |
| T-04 | 要約が失敗しても、文字起こしの状態は変わらない | PROC-12 |
| T-05 | メモだけの会話では `transcription` が `skipped` | PROC-22 |
| T-06 | 録音がそろっていない会話では `transcription` が `blocked` | PROC-21 |
| T-07 | 文字起こしが終わっていない会話の `summary` は `blocked` | PROC-21 |
| T-08 | 手入力の `summary` がある会話では `summary` が `done` | PROC-24 |
| T-09 | 参加名刺が無い会話では `classification` が `skipped` | PROC-22 |
| T-10 | 受け付けていない工程の `attempt` は 0 | PROC-06 |
| T-11 | 他のユーザーの会話・存在しない会話は 404 | PROC-26, PROC-27 |
| T-12 | 未ログインは 401 | PROC-26 |
| T-13 | 取得しても状態が変わらない（2 回取っても同じ） | PROC-28 |
| T-14 | 他の会話の状態が混ざらない | PROC-03 |
| T-15 | 録り直すと、後ろの工程の記録が消える（`done` のままにしない） | PROC-11 |
| T-16 | ジョブを積めなかったら `failed`（再実行可）になる | PROC-11, PROC-23 |

### 2 本目の PR（再実行）

| ID | 確認すること | 要件 |
|---|---|---|
| T-17 | 失敗した工程をやり直すと 202 で `queued`・`attempt` が 1 つ進む | PROC-30, PROC-31 |
| T-18 | 前の工程の状態は変わらない（作り直さない） | PROC-34 |
| T-19 | 試行番号が古いと 409（何も積まない） | PROC-32 |
| T-20 | 動いている工程（`queued`）は 409。連打しても重複して積まれない | PROC-32 |
| T-21 | 完了している工程は 409 | PROC-32 |
| T-22 | 前の工程が終わっていない工程は 409 | PROC-32 |
| T-23 | `Idempotency-Key` が無ければ 422 | PROC-30 |
| T-24 | 知らない工程名は 422 | PROC-01 |
| T-25 | ジョブを積めなければ 503 で、`failed` のまま再受付できる | PROC-33 |
| T-26 | 他のユーザーの会話は 404 | PROC-26 |
| T-27 | 失敗した OCR を、画像の再送なしでやり直せる（202） | PROC-40〜PROC-43 |
| T-28 | 画像が無い・完了している OCR は 409 | PROC-41 |
| T-29 | OCR の再試行も `Idempotency-Key` が必須。他のユーザーの名刺は 404 | PROC-40 |
| T-30 | 同じキーの再送でも、工程の状態の形で返る（積むのは 1 回だけ） | PROC-31 |
| T-31 | OCR の再試行も、同じキーの再送で OCR の状態の形で返る | PROC-42 |
| T-32 | OCR の再試行で積めなければ 503（`failed` のままでやり直せる） | PROC-44 |

---

## 9. 変更履歴

| 日付 | 内容 |
|---|---|
| 2026-12-20 | 初版（#70） |
| 2026-12-21 | セルフレビューを受けて、再送の応答の形（`PROC-31`・`PROC-42`）と OCR の再試行の 503（`PROC-44`）を追記し、T-30〜T-32 を足した（#70） |
| 2026-12-21 | 2 本目の PR（再実行）を実装し、`PROC-30` に `expected_attempt` は 0 以上と追記（#70） |
| 2026-12-21 | セルフレビューを受けて `PROC-11` に 2 点（録り直しで後ろの工程の記録を消す／積めなかったら `failed` に戻す）を追記し、T-15・T-16 を足した（#70） |
| 2026-12-21 | 実装時に明確化: 録音が無くても手入力の文字起こしがあれば `transcription` は `done`（`PROC-22` より `PROC-24` が優先）（#70） |
