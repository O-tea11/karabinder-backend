# 仕様: チームと、会話・録音の共有範囲

| 項目 | 内容 |
|---|---|
| 対象 Issue | #74 会話と録音の共有範囲を分けて管理できるようにする |
| 状態 | レビュー待ち |
| 作成日 | 2026-12-21 |
| 関連 | 学習ドキュメント [33-team-sharing.md](../33-team-sharing.md)、[auth.md](./auth.md)、[conversations.md](./conversations.md)、[conversation-audio.md](./conversation-audio.md)、[conversation-notes-recordings.md](./conversation-notes-recordings.md)、[conversation-participants.md](./conversation-participants.md) |

この仕様は、実装・テスト・レビューの基準です。方式の選定理由は学習ドキュメントに書き、ここには書きません。
表記（必須・推奨、要件 ID）は [specs/README.md](./README.md) に従います。

---

## 1. 範囲

### 1.1 この仕様に含むもの

- チームを作り、登録済みのユーザーをメールアドレスで加え、外し、チームを消すこと
- 会話の共有範囲（自分のみ・社内チーム）と、録音の共有範囲を**別々に**選ぶこと
- チームのほかのメンバーが、共有された会話を**読むだけ**の API。録音は、録音も共有されたときだけ取得できる

### 1.2 この仕様に含まないもの

| 項目 | 扱い |
|---|---|
| 招待メール・招待リンク | 作らない。登録済みのユーザーをメールアドレスで加える（`TEAM-08`） |
| 加えられる本人の同意 | 取らない。管理者は本人に断らずに加えられる。受け入れた危険は学習ドキュメント §1.1 |
| 複数のチームへの所属 | できない。1 人が入れるチームは 1 つ（`TEAM-02`） |
| 管理者の交代・複数の管理者 | 作らない。チームを作った人が管理者 |
| 共有された会話の編集 | できない。読むだけ |
| 名刺そのものの共有 | しない。共有された会話の参加者として、氏名・会社名・部署・役職だけを見せる（`TEAM-24`） |
| 共有された会話の検索・グループ分け・CSV | 対象にしない。それぞれ自分のデータだけ |
| 今ある本人用の API の変更 | しない。`/conversations/...` などは、これまでどおり持ち主だけが使える（`TEAM-20`） |

---

## 2. データ

### 2.1 `teams`（モデル `app/models/team.py` の `Team`）

| 列 | 型 | NULL | 備考 |
|---|---|---|---|
| `id` | integer | × | 主キー |
| `name` | varchar(100) | × | チーム名 |
| `created_at` | timestamptz | × | 既定 `now()` |

### 2.2 `team_members`（モデル `TeamMember`）

| 列 | 型 | NULL | 備考 |
|---|---|---|---|
| `team_id` | integer | × | `teams.id`。チームを消すと一緒に消える（`ON DELETE CASCADE`）。主キーの 1 つ目 |
| `user_id` | integer | × | `users.id`。ユーザーを消すと一緒に消える。主キーの 2 つ目。**一意**（`TEAM-02`） |
| `role` | varchar(16) | × | `admin` か `member`（CHECK 制約） |
| `created_at` | timestamptz | × | 加わった日時。既定 `now()` |

- **TEAM-01** チームの管理者（`admin`）はチームを作った 1 人だけとする。
- **TEAM-02** 1 人のユーザーが入れるチームは 1 つとする（`user_id` の一意制約）。

### 2.3 `conversations` に足す列

| 列 | 型 | NULL | 備考 |
|---|---|---|---|
| `share_scope` | varchar(16) | × | `private`（自分のみ）か `team`（社内チーム）。既定 `private` |
| `recording_share_scope` | varchar(16) | × | 録音（文字起こしを含む）の共有範囲。同じ 2 つ。既定 `private` |

- **TEAM-03** 既にある会話は、どちらも `private` になる（今の「本人だけが見られる」を変えない）。
- **TEAM-04** `recording_share_scope` が `team` なら、`share_scope` も `team` でなければならない（CHECK 制約）。会話を共有せずに録音だけを共有することはできない。

---

## 3. チームの API

すべてログインが必要（401）。

| メソッド | パス | 役割 | だれが |
|---|---|---|---|
| POST | `/teams` | チームを作る | チームに入っていない人 |
| GET | `/teams/me` | 自分のチームとメンバー | メンバー |
| POST | `/teams/me/members` | メンバーを加える | 管理者 |
| DELETE | `/teams/me/members/{user_id}` | メンバーを外す・自分が抜ける | 管理者（だれでも）・メンバー（自分だけ） |
| DELETE | `/teams/me` | チームを消す | 管理者 |

`TeamRead`: `id`、`name`、`my_role`（`admin` \| `member`）、`members`（`TeamMemberRead[]`。管理者が先、あとは加わった順）
`TeamMemberRead`: `user_id`、`email`、`role`、`joined_at`

- **TEAM-05** `POST /teams`（入力 `{"name": "..."}`。前後の空白を除いて 1〜100 文字）は 201 と `TeamRead` を返し、作った人を管理者にする。もうチームに入っていれば 409（`{"detail": "すでにチームに入っています"}`）。同時に 2 回送られても、チームは 1 つだけできる。
- **TEAM-06** チームに入っていない人の `GET /teams/me` と、`/teams/me/...` の操作は 404（`{"detail": "チームに入っていません"}`）。
- **TEAM-07** 管理者だけの操作をメンバーが行うと 403（`{"detail": "チームの管理者だけが行えます"}`）。
- **TEAM-08** `POST /teams/me/members` の入力は `{"email": "..."}`。メールアドレスはログインと同じく小文字にそろえて比べる。
  - 登録されていなければ 404（`{"detail": "ユーザーが見つかりません"}`）
  - 別のチームに入っていれば 409（`{"detail": "このユーザーは別のチームに入っています"}`）
  - もうこのチームにいれば 200、新しく加えたら 201。どちらも本文は `TeamMemberRead`
  - 加える途中でチームが消されたら 404（`TEAM-06` と同じ本文）。「別のチームに入っている」とは答えない
- **TEAM-09** `DELETE /teams/me/members/{user_id}` は 204。管理者は自分を外せない（409。`{"detail": "管理者はチームを抜けられません（チームを削除してください）"}`）。メンバーは自分だけを外せる（ほかの人なら 403）。チームにいない `user_id` は 404（`{"detail": "メンバーが見つかりません"}`）。
- **TEAM-10** `DELETE /teams/me` は 204。メンバーの所属もすべて消える。
- **TEAM-11** チームを抜けた・外された・チームが消えた人の会話は、**`share_scope` も `recording_share_scope` も `private` に戻す**。同じトランザクションで行う。
  共有範囲の変更（`TEAM-15`）やメンバーの追加と同時に起きても、抜けたあとに `team` の会話が残ってはならない（所属・チームの行をロックする）。
- **TEAM-12** メンバーの追加は、冪等キー（[idempotency.md](./idempotency.md)）を使わない。同じ人を 2 回加えても 1 人のまま（`TEAM-08` の 200）で、チームの作成は 1 人 1 つ（`TEAM-02`）のため。

---

## 4. 共有範囲の設定

| メソッド | パス | 役割 |
|---|---|---|
| GET | `/conversations/{conversation_id}/sharing` | 今の共有範囲 |
| PUT | `/conversations/{conversation_id}/sharing` | 共有範囲を変える |

`ConversationSharingRead` / 入力 `ConversationSharingUpdate`: `share_scope`、`recording_share_scope`（どちらも `private` \| `team`。入力ではどちらも必須、定義に無い項目は 422）

- **TEAM-13** どちらも会話の持ち主だけが使える。会話が無い・他のユーザーのものなら 404（`CONV-13` と同じ本文）。
- **TEAM-14** `recording_share_scope` が `team` で `share_scope` が `private` なら 422（`TEAM-04`）。
- **TEAM-15** どちらかを `team` にするとき、持ち主がチームに入っていなければ 409（`{"detail": "チームに入っていません"}`）。`private` に戻すのは、チームに入っていなくてもできる。
- **TEAM-16** 成功時は 200 と `ConversationSharingRead` を返す。

---

## 5. 共有された会話を読む API

| メソッド | パス | 役割 |
|---|---|---|
| GET | `/team/conversations` | チームに共有された会話の一覧 |
| GET | `/team/conversations/{conversation_id}` | 1 件 |
| GET | `/team/conversations/{conversation_id}/audio` | 録音（旧方式の単一録音） |
| GET | `/team/conversations/{conversation_id}/recordings/{recording_id}` | 録音 1 本 |

- **TEAM-17** 読めるのは、**今自分と同じチームにいる人**（自分を含む）が持ち主で、`share_scope` が `team` の会話だけとする。所属は読むたびに確かめる（外されたら、その時から読めない）。
- **TEAM-18** 一覧（`limit` 1〜100・既定 50、`offset` 0 以上）は、会った日時の新しい順、同じなら `id` の降順。チームに入っていなければ 404（`TEAM-06`）。
- **TEAM-19** 読めない会話（無い・共有されていない・チームが違う）は、どれも同じ 404（`{"detail": "会話記録が見つかりません (id=<id>)"}`）とする。
- **TEAM-20** 本人用の API（`GET /conversations/{id}`・`GET /conversations/{id}/audio`・`GET /conversations/{id}/recordings/{rid}` など）は変えない。共有された会話でも、持ち主でなければ 404 のまま。

### 5.1 返す形

`TeamConversationRead`（一覧の 1 件）:

| 項目 | 型 | 内容 |
|---|---|---|
| `id` | integer | 会話記録の ID |
| `owner` | `{user_id, email}` | 持ち主 |
| `met_at` | datetime | |
| `event_name` | string \| null | |
| `note` | string \| null | 会話のメモ |
| `summary` | string \| null | 要約 |
| `pain_points` | string[] | 課題 |
| `tags` | `TagRead[]` | 会話のタグ |
| `participants` | `{name, company, department, job_title}[]` | 参加者の名刺の一部（名刺 ID の昇順） |
| `recording_shared` | boolean | 録音も共有されているか |
| `recordings` | `{id, position, audio_url}[]` | 録音（共有されていなければ空の配列） |
| `audio_url` | string \| null | 旧方式の単一録音（共有されていない・無ければ null） |

`TeamConversationDetailRead`（1 件）: 上に `transcript`（string \| null）を足したもの。

- **TEAM-21** `recording_share_scope` が `private` なら、`recordings` は空、`audio_url` と `transcript` は null とする（文字起こしは録音の中身なので、録音と同じ範囲で扱う）。
- **TEAM-22** `audio_url` と `recordings[].audio_url` は、チーム用の取得 API（`/team/conversations/...`）の相対パスとする。
- **TEAM-23** 録音の取得は、`recording_share_scope` が `team` のときだけ 200 で返す。`private` なら、会話が読めても 404（`{"detail": "録音がありません"}`）とする。ヘッダーは本人用と同じ（`Cache-Control: private, no-cache`・`X-Content-Type-Options: nosniff`。`AUD-12`）。
- **TEAM-24** 参加者の名刺のうち、電話番号・メールアドレス・画像・メモ・名刺のタグは返さない。
- **TEAM-25** 一覧の問い合わせの回数は、会話の数によらず決まった数とする（N+1 にしない）。

---

## 6. テスト

| ファイル | 対象 | 必要なもの |
|---|---|---|
| `tests/test_teams.py` | チームの API | PostgreSQL |
| `tests/test_team_sharing.py` | 共有範囲の設定と、チーム用の読み取り API | PostgreSQL・RustFS（録音の取得） |
| `tests/test_team_concurrency.py` | 同時に起きた操作（T-22・T-23） | PostgreSQL（本物の接続 2 本。`db_session` を使わない） |

| ID | 確認すること | 要件 |
|---|---|---|
| T-01 | チームを作ると 201 で、作った人が管理者として入る | TEAM-05 |
| T-02 | もうチームに入っていれば 409。名前が空・101 文字は 422 | TEAM-05 |
| T-03 | チームに入っていなければ `GET /teams/me` は 404 | TEAM-06 |
| T-04 | 管理者がメールアドレスで加えると 201、もう一度で 200（1 人のまま）。大文字のアドレスでも見つかる | TEAM-08 |
| T-05 | 登録されていないアドレスは 404、別のチームの人は 409 | TEAM-08 |
| T-06 | メンバーが加える・ほかの人を外す・チームを消すと 403 | TEAM-07、TEAM-09 |
| T-07 | メンバーは自分で抜けられる。管理者は自分を外せない（409） | TEAM-09 |
| T-08 | チームを消すとメンバーはどこにも入っていない状態になる | TEAM-10 |
| T-09 | 抜けた・外された・チームが消えた人の会話は、共有範囲が `private` に戻る | TEAM-11 |
| T-10 | 共有範囲の取得と変更。既定は両方 `private` | TEAM-03、TEAM-16 |
| T-11 | 会話を共有せずに録音だけ共有すると 422 | TEAM-04、TEAM-14 |
| T-12 | チームに入っていないのに `team` にすると 409。`private` には戻せる | TEAM-15 |
| T-13 | 他のユーザーの会話の共有範囲は取得も変更も 404 | TEAM-13 |
| T-14 | 共有された会話がチームの一覧に出る。共有されていない会話・別のチームの会話は出ない | TEAM-17、TEAM-18 |
| T-15 | 共有されていない会話の 1 件取得は 404 | TEAM-19 |
| T-16 | 会話だけを共有したとき、録音・文字起こしは返らず、録音の取得はチーム用・本人用のどちらの URL も 404 | TEAM-20、TEAM-21、TEAM-23 |
| T-17 | 録音も共有すると、文字起こしが返り、チーム用の URL で録音を取得できる（単一の録音と複数の録音の両方） | TEAM-21〜TEAM-23 |
| T-18 | 参加者は氏名・会社名・部署・役職だけで、電話番号やメールアドレスは返らない | TEAM-24 |
| T-19 | 外されたメンバーは、その時から共有された会話を読めない | TEAM-17 |
| T-20 | 一覧の SELECT の本数は、会話が 1 件でも 5 件でも同じ | TEAM-25 |
| T-21 | 2 つ目のチームの作成は、DB の一意制約で断られる | TEAM-02、TEAM-05 |
| T-22 | 共有を team にする処理が所属を確かめた直後に本人が抜けても、会話は private で終わる（本物の接続 2 本） | TEAM-11、TEAM-15 |
| T-23 | チームを消している途中のメンバーの追加は、黙って消されずに断られる（本物の接続 2 本） | TEAM-08、TEAM-11 |
| T-24 | 一意制約以外の失敗（チームが無い・ユーザーが無い）を「すでにチームに入っています」にしない | TEAM-05、TEAM-08 |

---

## 7. 変更履歴

| 日付 | 内容 |
|---|---|
| 2026-12-21 | 初版（#74） |
| 2026-12-21 | レビューを受けて: `TEAM-11` に同時の操作でも team を残さないことを、`TEAM-08` にチームが消えた直後の 404 を追加。T-21 を実態に合わせ、T-22〜T-24 を追加。本人の同意を取らないことを §1.2 に明記 |
