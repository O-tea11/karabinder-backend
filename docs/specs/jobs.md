# 仕様: ジョブキュー（Redis + RQ）

| 項目 | 内容 |
|---|---|
| 対象 Issue | #21 Redis と RQ でジョブキュー基盤を作る |
| 状態 | 実装済み（PR #42） |
| 作成日 | 2026-12-08 |
| 関連 | 学習ドキュメント [08-job-queue.md](../08-job-queue.md)（方式を選んだ理由）、#24（OCR）、#25（文字起こし） |

この仕様は、実装・テスト・レビューの基準です。方式の選定理由は学習ドキュメントに書き、ここには書きません。
表記（必須・推奨、要件 ID）は [specs/README.md](./README.md) に従います。

---

## 1. 範囲

### 1.1 この仕様に含むもの

- ローカル開発用の Redis を `docker-compose.yml` で起動する
- ジョブを積む関数と、worker（ジョブを実行する別プロセス）を起動するコマンド
- 動作確認用のサンプルのジョブ（`ping`）
- ジョブの状態を返す API（`GET /jobs/{job_id}`）
- CI で Redis を使うテストを動かす

### 1.2 この仕様に含まないもの

| 項目 | 扱い |
|---|---|
| OCR・文字起こし・要約などの実際のジョブ | #24 以降 |
| ジョブを積む API（ジョブはアプリの内部から積む） | 各機能の Issue |
| 本番の Redis と worker の置き場所 | #22、#23 |

### 1.3 Issue からの変更

Issue #21 には前提として #17 が書かれていますが、#17 を待たずに実装します。
「他のユーザーのジョブには 404」は、ジョブを積んだユーザーの ID をジョブに記録することで実現します（§5）。ユーザーは #16 で作成済みです。

---

## 2. 用語

| 用語 | 意味 |
|---|---|
| ジョブ | 後で実行する 1 つの処理（関数と引数の組）。ID を持つ |
| キュー | 実行を待つジョブの列。このアプリでは `default` の 1 つだけ |
| worker | キューからジョブを取り出して実行する、API とは別のプロセス |
| 公開の状態 | API で返すジョブの状態（§5.2 の 4 種類） |

---

## 3. ローカルの Redis（docker-compose）

| 項目 | 値 |
|---|---|
| サービス名 | `redis` |
| イメージ | `redis:8.12.1-alpine`（版を固定する） |
| ポート | `6379` |
| 認証 | なし（ローカル専用） |
| データ | 名前付き volume `redisdata` を `/data` にマウント |
| ヘルスチェック | `redis-cli ping` |

- **JOB-01** `docker compose up -d` で PostgreSQL・RustFS と一緒に起動する。

---

## 4. 設定値

| 環境変数 | 型 | 既定値 | 規則 |
|---|---|---|---|
| `REDIS_URL` | string | `redis://localhost:6379/0` | `redis://` または `rediss://`（TLS）で始まる |

- **JOB-02** `.env.example` にキーを追加する（値は空。空なら既定値が使われる）。

---

## 5. ジョブ

### 5.1 ジョブを積む（`app/workers/queue.py`）

| 名前 | 内容 |
|---|---|
| `enqueue(func, *args, user_id: int, settings=None) -> Job` | ジョブを `default` キューに積み、RQ の `Job` を返す |
| `fetch_job(job_id: str, *, settings=None, connection=None) -> Job \| None` | ID でジョブを取得する。無ければ `None`。`connection` を渡すとその Redis から取得する（API では依存関係のキューの接続を使う） |
| `job_owner_id(job: Job) -> int \| None` | ジョブを積んだユーザーの ID（記録が無ければ `None`） |
| `get_queue(settings=None) -> Queue` | `default` キュー |
| `get_redis(settings=None) -> Redis` | Redis のクライアント。URL ごとに 1 つを使い回す |
| `public_status(job: Job) -> PublicJobStatus` | §5.2 の公開の状態に変換する |

- **JOB-03** `enqueue` は、ジョブを積んだユーザーの ID を `job.meta["user_id"]` に記録する。
- **JOB-04** ジョブには次の値を設定する。

| 値 | 設定 | 理由の要約 |
|---|---|---|
| 実行時間の上限（`job_timeout`） | 10 分 | 止まらないジョブで worker を占有しない |
| 完了したジョブの結果を残す時間（`result_ttl`） | 1 日 | 状態を確認できる期間 |
| 失敗したジョブを残す時間（`failure_ttl`） | 7 日 | 原因を調べる期間 |

- **JOB-05** `app/workers/` は FastAPI に依存しない。

### 5.2 公開の状態

RQ の状態を、API では次の 4 種類にまとめて返す。

| 公開の状態 | 意味 | RQ の状態 |
|---|---|---|
| `queued` | 待機中 | `created`、`queued`、`deferred`、`scheduled`、`rate_limited`、`ready_to_enqueue` |
| `started` | 実行中 | `started` |
| `finished` | 完了 | `finished` |
| `failed` | 失敗 | `failed`、`stopped`、`canceled` |

- **JOB-06** 上の表に無い RQ の状態は `queued` として扱わず、`failed` として扱う（未知の状態で「待機中」と表示し続けないため）。

### 5.3 サンプルのジョブ

- **JOB-07** `app/workers/tasks/ping.py` に `ping(message: str) -> str` を置く。`"pong: " + message` を返す。
- 動作確認用に、ユーザー ID を指定して `ping` を積み、ジョブ ID を表示するコマンドを用意する。

```bash
uv run python -m app.workers.tasks.ping <ユーザーID> [メッセージ]
```

---

## 6. worker

```bash
uv run python -m app.workers
```

- **JOB-08** worker は RQ の `SimpleWorker`（ジョブを同じプロセスの中で実行する）を使い、`default` キューを処理する。Windows・macOS・Linux で同じコマンドで動く。
- **JOB-09** Redis の接続先は `REDIS_URL`（アプリと同じ設定）から読む。
- README に起動方法を書く。

---

## 7. API: `GET /jobs/{job_id}`

**リクエスト**

- 認証: 必須（`Authorization: Bearer <access_token>`）
- `job_id`: 1〜64 文字

**レスポンス**

| 状況 | ステータス | 本文 |
|---|---|---|
| 自分が積んだジョブがある | **200** | `JobRead`（下記） |
| ジョブが無い、期限切れで消えた、**他のユーザーのジョブ** | **404** | `{"detail": "ジョブが見つかりません"}` |
| 未ログイン・トークンが不正 | **401** | （`docs/specs/auth.md` §5.3 と同じ） |
| Redis に接続できない | **503** | `{"detail": "ジョブキューに接続できません"}` |

```json
{
  "id": "2f6c1c9e-...",
  "status": "finished",
  "enqueued_at": "2026-12-08T03:00:00Z",
  "started_at": "2026-12-08T03:00:01Z",
  "ended_at": "2026-12-08T03:00:01Z"
}
```

| フィールド | 型 | 内容 |
|---|---|---|
| `id` | string | ジョブ ID |
| `status` | `"queued"` \| `"started"` \| `"finished"` \| `"failed"` | §5.2 |
| `enqueued_at` | datetime \| null | キューに積んだ日時（タイムゾーン付き） |
| `started_at` | datetime \| null | 実行を始めた日時 |
| `ended_at` | datetime \| null | 完了または失敗した日時 |

- **JOB-10** 他のユーザーのジョブは、存在しない場合と同じ 404 にする（存在自体を知らせない）。
- **JOB-11** ジョブの戻り値と、失敗したときの例外・スタックトレースは返さない（内部の情報や個人情報が含まれうるため）。結果は各機能が DB などに保存して返す。
- **JOB-12** キューは依存関係（`Depends`）で受け取り、テストで差し替えられるようにする。

---

## 8. CI

- **JOB-13** `.github/workflows/ci.yml` に、§3 と同じイメージの `redis` サービスを追加し、ヘルスチェックが通るまで待つ。
- **JOB-14** worker はログの出力を設定し、`app.*` が `INFO` で出す進み具合を画面に出す（設定しないと WARNING 以上しか出ず、ジョブが何をしているか分からないため）。ログには会話の本文を出さず、長さや件数だけを出す。

---

## 9. テスト（受け入れ条件）

本物の Redis に接続して確認する（モックしない）。テストは Redis の DB 番号 15 を使い、テストごとに空にする（開発用の DB 0 を汚さないため）。
worker はテストの中で `SimpleWorker` をバーストモード（キューが空になったら終わる）で動かす。

| ID | 内容 | 確認する要件 |
|---|---|---|
| T-01 | `enqueue` で積んだジョブの `meta["user_id"]` に、指定したユーザー ID が入る。`job_timeout`・`result_ttl`・`failure_ttl` が §5.1 のとおり | JOB-03, JOB-04 |
| T-02 | `ping` を積んで worker を動かすと、ジョブが完了し、戻り値が `"pong: ..."` になる | JOB-07, JOB-08 |
| T-03 | 例外を投げるジョブは `failed` になる | §5.2 |
| T-04 | `public_status` が RQ の各状態を §5.2 のとおりに変換する（未知の状態は `failed`） | §5.2, JOB-06 |
| T-05 | 自分のジョブの `GET /jobs/{id}` は、積んだ直後は `queued`、worker の後は `finished` と日時を返す | §7 |
| T-06 | 失敗したジョブの `GET /jobs/{id}` は `failed` を返し、例外の内容を含まない | JOB-11 |
| T-07 | 他のユーザーのジョブと、存在しないジョブは同じ 404 | JOB-10 |
| T-08 | 未ログインは 401 | §7 |
| T-09 | Redis に接続できないときは 503 | §7 |
| T-10 | OpenAPI に `/jobs/{job_id}` が載り、セキュリティの指定がある | §7 |

あわせて、CI と同じチェックがすべて通ること。

---

## 10. 実装の構成

| ファイル | 内容 |
|---|---|
| `docker-compose.yml` | `redis` サービスと `redisdata` volume |
| `.github/workflows/ci.yml` | `redis` サービス |
| `app/core/config.py` | `redis_url` |
| `app/workers/queue.py`（新規） | §5.1 |
| `app/workers/__main__.py`（新規） | worker の起動（§6） |
| `app/workers/tasks/ping.py`（新規） | §5.3 |
| `app/schemas/job.py`（新規） | `JobRead` |
| `app/api/deps.py` | キューの依存関係 |
| `app/api/routes/jobs.py`（新規） | §7 |
| `.env.example` | `REDIS_URL` |
| `pyproject.toml` / `uv.lock` | `rq`（`redis` も一緒に入る） |
| `tests/conftest.py` | テスト用の Redis（DB 15）を用意して空にするフィクスチャ |
| `tests/test_jobs.py`（新規） | §9 |
| `README.md` | Redis と worker の起動方法 |

---

## 11. 変更履歴

| 日付 | 内容 |
|---|---|
| 2026-12-08 | 初版 |
| 2026-12-15 | JOB-14 を追加（#26）。worker のログ設定が無く、ジョブの進み具合が画面に出ていなかった |
