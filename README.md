# karabinder-backend

名刺管理アプリ（会話メモ付き）のバックエンドです。
イベントでの名刺交換時の会話を録音・文字起こしし、名刺情報と紐づけて「誰とどんな話をしたか」を残すことを目的としています。

**構成**: FastAPI(バックエンド) + PostgreSQL/pgvector + Expo(React Native、フロントエンド)

| リポジトリ | 内容 |
|---|---|
| **karabinder-backend**（このリポジトリ） | FastAPI / SQLAlchemy / Alembic。REST API を提供する |
| [karabinder-frontend](https://github.com/ad2605at-ctrl/karabinder-frontend) | Expo(React Native) / TypeScript。アプリの画面 |

フロントとバックエンドは REST API(JSON) で連携し、FastAPI が出力する OpenAPI 仕様からフロント側の TypeScript 型を生成します。

> **現在の状況**: Phase 2（DB 接続とマイグレーション）まで完了しています。PostgreSQL に `cards` テーブルを作り、`/health/db` で接続状態を確認できます。
> 名刺の登録・取得（CRUD API）は Phase 3 で実装します。

---

## ディレクトリ構成

```
karabinder-backend/
├── .env.example              # 環境変数のテンプレート(値はダミー。Git に含める)
├── .python-version           # 使う Python のバージョンを固定(uv が読む)
├── pyproject.toml            # 依存ライブラリ・ツール設定
├── uv.lock                   # 依存の厳密なバージョン(Git に含める)
├── docker-compose.yml        # PostgreSQL(pgvector)・RustFS・Redis をローカルで起動
├── alembic.ini               # マイグレーション設定
├── alembic/versions/         # マイグレーションファイル
├── app/
│   ├── main.py               # FastAPI インスタンス生成・ルーター登録・CORS
│   ├── core/                 # 設定読み込み(config.py)・認証基盤(security.py)
│   ├── db/                   # engine / SessionLocal / get_db / DeclarativeBase
│   ├── models/               # SQLAlchemy モデル(= DB のテーブル)
│   ├── schemas/              # Pydantic スキーマ(= API の入出力)
│   ├── crud/                 # DB 操作の関数
│   ├── api/
│   │   ├── deps.py           # 共通の依存関係(get_current_user など)
│   │   └── routes/           # エンドポイント(health, cards, conversations...)
│   └── workers/              # ジョブキューのタスク(OCR・文字起こし・要約)
├── tests/
└── docs/                     # 学習・設計ドキュメント
```

各層の責務とリクエストが通る道は [docs/02-project-structure.md](docs/02-project-structure.md) を参照してください。

### なぜ `models/` と `schemas/` を分けるのか

`models/` は DB のテーブル構造（SQLAlchemy）、`schemas/` は API でやり取りする形（Pydantic）です。
両者を分けることで、DB に持っているが API では返したくない項目を自然に除外できます。

---

## ドキュメント

| No. | ドキュメント | 内容 |
|---|---|---|
| 01 | [FastAPI まとめ](docs/01-fastapi.md) | フレームワークの選定理由、Starlette / Pydantic / ASGI、依存性注入、async の使い分け |
| 02 | [初期構成の設計](docs/02-project-structure.md) | ディレクトリ構成、各層の責務、ツール選定、Phase 分け |

学習ドキュメントの全体の一覧は [docs/README.md](docs/README.md) にあります。

機能ごとの**仕様書**（API の入出力・DB の定義・テストで確かめること）は [docs/specs/](docs/specs/README.md) に置きます。
Issue に対応する仕様書がある場合は、実装の前に読み、その要件に沿って実装・テスト・レビューを行います。

AI エージェント（Claude Code、Codex など）向けの指示は [AGENTS.md](AGENTS.md) にあります。

---

## 前提条件

ローカルで動かす場合は以下が必要です。

- **Python 3.13**（uv が自動で用意するので手動インストールは不要）
  - 3.14 以上は使えません。OCR 候補の YomiToku が `<3.14` を要求しているためです。
- **uv**（パッケージ管理）
- **Docker / Docker Compose**（PostgreSQL・RustFS・Redis をローカルで動かすため）
- **Git**

```powershell
winget install --id astral-sh.uv
winget install --id Docker.DockerDesktop
```

導入後、`uv --version` と `docker --version` が応答すれば準備完了です。

> **なぜ uv か**: Python 本体のバージョン管理まで uv 1 つで済むため、Windows でも pyenv を別途入れる必要がありません。
> インストールも Rust 実装で高速です（詳細は [docs/02-project-structure.md](docs/02-project-structure.md) §5.1）。

---

## セットアップ

### 1. データベース・ストレージ・Redis を起動する

```bash
docker compose up -d
```

次の 3 つが起動します。`docker compose ps` で状態、`docker compose logs db`（または `storage`・`redis`）でログを確認できます。

| サービス | 場所 | 用途 |
|---|---|---|
| PostgreSQL（pgvector 入り） | `localhost:5432` | 名刺・会話などのデータ |
| RustFS（S3 互換ストレージ） | `localhost:9000`（管理画面は `http://localhost:9001`） | 名刺画像・録音 |
| Redis | `localhost:6379` | ジョブキュー（OCR・文字起こしなどの重い処理を worker に渡す） |

管理画面にはアクセスキー `karabinder`、シークレットキー `karabinder-local-storage-secret` でログインできます（ローカル専用の値です）。

### 2. 依存ライブラリをインストールする

```bash
uv sync
```

`uv.lock` に記録された**厳密なバージョン**で環境が再現されます。Python 3.13 も uv が自動で用意します。

### 3. 環境変数を設定する

```bash
cp .env.example .env
```

`.env` には DB の接続先や API キーを書きます。**`.env` は絶対にコミットしないでください**（`.gitignore` 済み）。

### 4. マイグレーションを適用する

```bash
uv run alembic upgrade head
```

DB にテーブルを作成します。`alembic current` で適用状況を確認できます。

続けて、ストレージにバケット（ファイルを入れる入れ物）を作ります。何度実行しても問題ありません。

```bash
uv run python -m app.core.storage
```

### 5. 開発サーバーを起動する

```bash
uv run fastapi dev app/main.py
```

| URL | 内容 |
|---|---|
| http://localhost:8000/health | 疎通確認（DB には依存しない） |
| http://localhost:8000/health/db | DB の接続確認と、適用済みマイグレーションの確認 |
| http://localhost:8000/docs | Swagger UI。ブラウザから API を試せる |
| http://localhost:8000/openapi.json | OpenAPI 仕様（フロントの型生成に使う） |

名刺の API（`/cards`）はログインが必要で、ログイン中のユーザーの名刺だけを扱います。
`/docs` で試すときは、`POST /auth/register` でユーザーを作り、右上の **Authorize** ボタンからそのメールアドレスとパスワードでログインしてください。

名刺は `GET /exports/cards.csv` で CSV に書き出せます（最後に会った日時と最新の会話の要約を含みます）。`?from=2026-12-01&to=2026-12-31` のように、会った期間で絞ることもできます。BOM 付きの UTF-8 なので、Excel で開いても文字化けしません。応答は JSON ではないので、フロントからは `fetch` の `blob()` などで受け取ります。仕組みは [docs/16-csv-export.md](docs/16-csv-export.md) を参照してください。

名刺にはタグを付けられます（`POST /cards/{card_id}/tags` に `{"name": "展示会A"}`）。自分のタグの一覧は `GET /tags`、タグでの絞り込みは `GET /cards?tag=展示会A` です。タグの名前の変更は `PATCH /tags/{tag_id}`、削除は `DELETE /tags/{tag_id}` です。仕組みは [docs/17-card-tags.md](docs/17-card-tags.md) を参照してください。

### 6. worker を起動する（ジョブを動かすとき）

OCR や文字起こしのような時間のかかる処理は、API とは別のプロセス（worker）が実行します。
ジョブを動かすときは、開発サーバーとは**別のターミナル**で起動してください。

```bash
uv run python -m app.workers
```

Ctrl+C で止まります。worker を起動していなくても API は動きますが、ジョブは「待機中」のまま進みません。

動作確認用のサンプルのジョブも用意しています。ユーザー ID を指定して積み、表示されたジョブ ID を、そのユーザーでログインして `GET /jobs/{job_id}` で確かめます。

```bash
uv run python -m app.workers.tasks.ping 1 hello
```

仕組みは [docs/08-job-queue.md](docs/08-job-queue.md) を参照してください。

#### 名刺画像の OCR を動かすとき

名刺画像の OCR（YomiToku）は、PyTorch を含む重いライブラリ（約 1 GB）を使うため、**任意の依存**にしています。
`uv sync` だけでは入りません。OCR を動かす・試すときだけ、次のコマンドで入れてから worker を起動します。

```bash
uv sync --extra ocr
uv run python -m app.workers
```

- 初回の OCR では、YomiToku のモデルを HuggingFace からダウンロードします（以後はキャッシュを使います）。画像や文字を外部に送ることはありません。
- 後で `--extra ocr` を付けずに `uv sync` を実行すると、YomiToku は削除されます。
- OCR を入れていなくても、API の起動・テスト・CI のチェックはすべて動きます（YomiToku を使うテストだけが skip されます）。

名刺画像をアップロードすると OCR のジョブが積まれ、`GET /cards/{card_id}/ocr` で状態と下書きを確かめられます。
仕組みは [docs/15-card-ocr.md](docs/15-card-ocr.md) を参照してください。

#### 文字起こしのモデルについて

録音をアップロードすると、worker が faster-whisper で文字起こしをします（音声は外部に送りません）。
**初回のジョブで、モデル（`large-v3-turbo` で 1.5 GB ほど）が `models/whisper/` にダウンロードされます。**
ダウンロードの間ジョブは進まないので、最初の 1 回だけ時間がかかります（`models/` は `.gitignore` で除外済み）。

処理にかかる時間は、worker を動かす機械によって大きく変わります。4 コアの CPU（GPU 無し）では **10 分の録音で約 4 分**でした（実時間の 0.38 倍。詳細は [docs/14-transcription.md](docs/14-transcription.md) §6）。手元の目安を測るには次を実行します。

```bash
uv run python -m scripts.measure_transcription <音声ファイル>
```

モデルを替える・GPU を使う場合は、`.env` の `TRANSCRIPTION_*`（`.env.example` を参照）で設定します。
仕組みと選定の理由は [docs/14-transcription.md](docs/14-transcription.md) にあります。

#### 要約のモデルについて（初回だけ取得が必要）

文字起こしが終わると、続けて要約のジョブが積まれます。要約もテキストを外部に送らず、`docker compose` で起動する **Ollama**（同じ機械の中の LLM）で行います。

**初回だけ、モデルの取得が必要です。**（取得しないと要約のジョブは失敗します）

```bash
docker compose exec ollama ollama pull qwen2.5:7b
```

モデルを替える場合は、`.env` の `SUMMARY_MODEL` を設定したうえで、そのモデル名で `ollama pull` します。CPU で動かすので、大きいモデルほど待ち時間が延びます（既定は約 4.7 GB の 7B。遅すぎる場合は `qwen2.5:3b` に下げられますが、要約から後半の内容が落ちやすくなります）。

要約は「もっともらしいが事実と違う」という壊れ方をするため、**文字起こしと見比べて確かめる**手順を [docs/18-summary.md](docs/18-summary.md) §7 に置いています。仕組みと選定の理由も同じドキュメントにあります。

### フロントエンド側の型生成

フロント担当は、起動中のバックエンドから TypeScript の型を生成できます。

```bash
npx openapi-typescript http://localhost:8000/openapi.json -o src/types/api.d.ts
```

これによりバックエンドの変更がフロントの型エラーとして現れ、仕様のズレを防げます。

---

## テスト・Lint の実行

PR を出す前に、CI と同じチェックをローカルで流しておくと手戻りが減ります。

```bash
uv run ruff check .          # Lint(問題の検出)
```

```bash
uv run ruff format .         # 自動整形
```

```bash
uv run mypy app              # 型チェック
```

```bash
uv run pytest                # テスト
```

> テストは本物の PostgreSQL・RustFS・Redis に接続します。事前に `docker compose up -d` と
> `uv run alembic upgrade head` を実行してください。DB が無いと `/health/db` の
> テストが失敗します。

### マイグレーション（Alembic）

モデル（`app/models/`）を変更したら、マイグレーションを作成して適用します。

```bash
uv run alembic revision --autogenerate -m "変更内容の説明"
```

```bash
uv run alembic upgrade head
```

| コマンド | 内容 |
|---|---|
| `alembic current` | 今どこまで適用済みか |
| `alembic history` | マイグレーションの履歴 |
| `alembic downgrade -1` | 1 つ前の状態に戻す |
| `alembic check` | モデルと DB の状態が一致しているか（CI でも実行） |

生成されたファイルは `alembic/versions/` に入ります。**自動生成の結果は必ず目で確認**してください
（列の削除やリネームは、意図と違う操作に変換されることがあります）。

> **Ruff** は従来の flake8(lint) + black(整形) + isort(import 並べ替え) を 1 つにまとめたツールです。
> Rust 実装で数十倍速く、設定も `pyproject.toml` に集約できます。

---

## チーム内での約束事

- `main` ブランチへの直 push は禁止。作業は feature ブランチを切り、Pull Request 経由でマージする。
- PR のタイトル・本文・コミットメッセージの書き方は「[PR とコミットメッセージの書き方](#pr-とコミットメッセージの書き方)」に従う（本文が空の PR は不可）。
- PR を作成すると GitHub Actions の CI（`.github/workflows/ci.yml`）が自動実行され、lint / 型チェック / テストが通ることを確認してからマージする。
- CI を発火させたくない変更（ドキュメントのみ等）は、コミットメッセージに `[skip ci]` を含めると GitHub Actions の実行をスキップできる。
- 大きいバイナリファイルはリポジトリにコミットしない（必要になった時に `.gitignore` へ追記する）。
  - 具体例: 文字起こしモデルのキャッシュ（faster-whisper の `large-v3-turbo` など数 GB）、OCR モデル、録音した音声ファイル、名刺画像。
  - 画像・音声は S3 互換のオブジェクトストレージに置き、DB には URL のみ保存する方針。
- branch の命名規則は `(name)/(変更箇所)`。
  - 例: `nakai/update-readme`、`nakai/cards-crud`
- 環境変数（API キーなど秘匿情報）は `.env` に置き、コミットしない。
  - 新しい環境変数を追加したら、**値を書かずに** `.env.example` にキーだけ追記して共有する。

### このプロジェクト特有の注意

- **会話の録音データ・文字起こしテキストはリポジトリに入れない。** 第三者の個人情報を含むため、
  テスト用の音声も実際の会話ではなくダミーを使う。
- 外部 API に音声やテキストを送る実装を追加する場合は、PR の `## 設計メモ / スコープ外` に
  「何を・どこへ送るか」を明記する（個人情報保護法の確認対象になるため）。

---

## 開発の流れ

初めて開発に参加する場合は、大まかに以下の流れになります。

1. GitHub の Issues から着手するタスクを選ぶ（担当が決まっていないものを選ぶか、チームに確認する）。
2. `main` を最新化してから、命名規則（`(name)/(変更箇所)`）に沿ってブランチを切る。

```bash
git checkout main
git pull origin main
git checkout -b (name)/(変更箇所)
```

3. 上記の「セットアップ」を参考にローカルで起動し、動作を確認しながら実装する。
4. コミット前に「テスト・Lint の実行」のコマンドをローカルで流し、エラーがないことを確認する。
5. 変更を push し、GitHub 上で Pull Request を作成する（対象は `main`）。本文は自動で入る雛形（`.github/pull_request_template.md`）を埋める。詳細は「[PR とコミットメッセージの書き方](#pr-とコミットメッセージの書き方)」。
6. PR 作成をトリガーに CI が自動実行されるので、通過を確認する。ドキュメントのみの変更など CI を回す必要がない場合は、コミットメッセージに `[skip ci]` を含める。
7. レビューを受けてマージする。

わからないことがあれば、遠慮せずチームに質問してください。

---

## PR とコミットメッセージの書き方

レビューと、あとから履歴を追う人（数週間後の自分を含む）のために、PR とコミットメッセージには「何を・なぜ」を残します。
**本文が空の PR・要約だけのコミットメッセージはレビューできないので不可**です。

### PR タイトル

`<領域>: <日本語の要約> (#Issue番号)` の形式にします。

| 領域 | 対象 |
|---|---|
| `api:` | エンドポイント・スキーマの追加や変更（`app/api/`、`app/schemas/`） |
| `db:` | モデル・マイグレーション（`app/models/`、`alembic/`） |
| `worker:` | ジョブキュー・OCR・文字起こし・要約（`app/workers/`） |
| `infra:` | Docker・CI・依存ライブラリ・設定（`docker-compose.yml`、`pyproject.toml`） |
| `docs:` | ドキュメントのみの変更 |

横断的な変更は `feat:` / `fix:` / `refactor:` などでも可です。

- 例: `api: 名刺の CRUD エンドポイントを追加 (#12)`
- 例: `db: conversations テーブルに embedding カラムを追加 (#21)`
- 例: `worker: 録音チャンクの文字起こしジョブを追加 (#33)`

### PR 本文

新しい PR を作ると `.github/pull_request_template.md` の雛形が入るので、それを埋めます。

| セクション | 必須 | 内容 |
|---|---|---|
| `Closes #NN` | ○ | 対応する Issue。複数なら複数行。これで Issue が自動クローズ・相互リンクされる |
| `## 概要` | ○ | 何を・なぜ。親 Issue との関係。1〜3 文 |
| `## 変更点` | ○ | 主要な変更をファイル / 観点ごとに箇条書き。新規ファイルは `(新規)`。sub-issue をまとめる PR はチェックリストでも可 |
| `## 設計メモ / スコープ外` | 任意 | 自明でない実装判断・既知の制約・今回扱わない範囲・follow-up issue 番号。レビューの疑問を先回りで潰す |
| `## 動作確認` | ○ | 実際に流したチェックとその結果。CI と同じチェック（下記）＋手動確認した手順・結果 |

- レビュー指摘に対応したら、対応内容と対応しなかったもの（＋理由）を PR にコメントで残します。
- 別 issue に切り出したものは PR 本文か commit メッセージに issue 番号を書きます（例: `follow-up: ページネーション未対応 → #117`）。
- API の形が変わる PR では、`## 変更点` にエンドポイントとリクエスト / レスポンスの差分を書きます。
  フロント側の型生成に影響するため、**フロント担当がレビューで気づけるようにする**ことが目的です。

### コミットメッセージ

- 1 行目: `<領域>: <要約>`（PR タイトルと同じ書式。`#Issue番号` は本文の `Closes #NN` に寄せてもよい）
- 本文: 変更の理由・背景・非自明な判断を書く。差分を読めば分かる「何をしたか」だけでなく「**なぜそうしたか**」を残す
- 対応 Issue は本文に `Closes #NN`
- WIP の細かいコミットを積んだ PR でも、少なくとも PR 本文はまとめて上記の体裁にする

```
api: 名刺一覧に業界での絞り込みを追加

課題感での検索(#12)の前段として、まず業界による単純な絞り込みを実装した。
意味検索(pgvector)は埋め込みモデルの選定が終わっていないため別 PR とする。

follow-up: 課題感での意味検索 → #45

Closes #38
```

### CI をスキップしたいとき

ドキュメントのみの変更など CI を回す必要がない場合は、コミットメッセージに `[skip ci]` を含めます。

---

## CI

`.github/workflows/ci.yml` で以下を自動実行します（`main` ブランチへの push および全ブランチからの Pull Request がトリガー）。
デプロイ（CD）は現時点では対象外で、まずローカルで動くことを優先します。

- Ruff による lint・フォーマット確認（`ruff check` / `ruff format --check`）
- mypy による型チェック
- Alembic のマイグレーション適用と、適用漏れの確認（`alembic upgrade head` / `alembic check`）
- pytest によるテスト（PostgreSQL の service コンテナに接続して実行）

フロントエンド（ESLint・型チェック・テスト）は [karabinder-frontend](https://github.com/ad2605at-ctrl/karabinder-frontend) 側の CI で実行します。

`actions/setup-python` は使っていません。uv が `.python-version` を読んで Python 本体を用意するためです。
`uv sync --locked` は `uv.lock` の通りにインストールする指定で、`pyproject.toml` と `uv.lock` が
ずれている場合は CI が失敗します（lock の更新忘れを検出できます）。

---

## 困ったときは

- `uv: command not found` → uv が入っていないか、PATH が通っていません。PowerShell を再起動して `uv --version` を試してください。
- `docker: command not found` / `Cannot connect to the Docker daemon` → Docker Desktop が起動していません。タスクトレイのクジラのアイコンが動いている状態か確認してください。
- Windows で `failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine` → Docker Desktop のエンジンが動いていません。`docker version` を実行し、`Client:` だけが表示されて `Server:` が無ければこれです。`Context: desktop-linux` と出ていれば Docker Desktop 自体はインストール済みなので、スタートメニューから起動し、ウィンドウ左下が "Engine running" になるまで待ってください。
- `alembic` コマンドが `UnicodeDecodeError: 'cp932' codec can't decode byte ...` で失敗する → `alembic.ini` に ASCII 以外の文字（日本語など）が入っています。Alembic はこのファイルを実行環境のロケール（日本語版 Windows では cp932）で読むため、UTF-8 の日本語を読めません。`alembic.ini` は ASCII のみで書き、説明は `alembic/env.py` か `docs/` に書いてください（`uv run pytest` がこれを検出します）。
- DB に繋がらない（`connection refused`） → `docker compose ps` でコンテナが `running` か確認。`.env` の `DATABASE_URL` のポートが `docker-compose.yml` と一致しているかも確認してください。
- `alembic upgrade head` でエラー → DB が起動しているか、`alembic/versions/` に未適用のマイグレーションが残っていないか確認してください。
- ポートが使用中というエラー → 既に起動している `fastapi dev` や `docker compose` が残っていないか確認して停止してください（`docker compose down`）。
- `/docs` が開けない → サーバーの起動ログにエラーが出ていないか確認してください。`.env` の値が足りないと起動時点で落ちます（pydantic-settings が型検証するため）。
