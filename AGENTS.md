# AGENTS.md

AI エージェント（Claude Code、Codex など）がこのリポジトリで作業するときの指示です。
人間向けの説明は [README.md](README.md) にあり、ルールの正本も README です。ここでは要点と、エージェントが見落としやすい点を書きます。

## このリポジトリ

名刺管理アプリ Karabinder（会話メモ付き）のバックエンドです。FastAPI・SQLAlchemy 2.0・Alembic・PostgreSQL（pgvector）を使い、Python 3.13 と uv で動かします。
フロントエンドは別リポジトリ（ad2605at-ctrl/karabinder-frontend、Expo）です。

作業は GitHub の Issue 単位で進めます。マイルストーン（Phase 3〜6）は大まかな順番を表します。

## ドキュメントの種類

| 置き場所 | 種類 | 使い方 |
|---|---|---|
| `docs/specs/` | **仕様書** | 実装・テスト・レビューの基準。**Issue に対応する仕様書があれば、実装の前に必ず読み、その要件（`AUTH-01` などの ID）とテスト（`T-01` など）に従う** |
| `docs/`（番号付き） | 学習ドキュメント | 技術の仕組みと、その方式を選んだ理由 |

- 実装中に仕様と違う判断が必要になったら、勝手に実装を変えず、仕様書を同じ PR で直して末尾の「変更履歴」に書く。PR の「設計メモ」にも理由を書く。
- 新しい機能を設計するときは、`docs/specs/README.md` の書き方に従って仕様書を作り、`docs/specs/README.md` の一覧に加える。
- 仕様書には理由を書かず学習ドキュメントへリンクする。学習ドキュメントには細かい値を書かず仕様書を参照する。

## チェック（PR の前に必ず通す。CI と同じ）

```bash
docker compose up -d            # テストは本物の PostgreSQL・RustFS・Redis に接続する（モックしない）
uv run alembic upgrade head
uv run ruff check .
uv run ruff format --check .
uv run mypy app                 # strict
uv run alembic check            # モデルとマイグレーションのずれを検出
uv run pytest
```

- OCR（`app/ocr/`・`app/workers/tasks/ocr.py`）を変えたときは、`uv sync --extra ocr` で YomiToku を入れて `uv run pytest` も流す。本物の YomiToku で読むテスト（`tests/test_ocr_yomitoku.py`）は、YomiToku が入っている環境でだけ動き、CI では skip される。
- YomiToku・PyTorch などの `ocr` の依存は、モジュールの先頭で import しない（API と CI は入れずに動かすため。`docs/specs/card-ocr.md` OCR-02）。numpy は通常の依存になった（課題のグループ分け。`docs/specs/clusters.md`）ので、先頭で import してよい。

## 守ること

- `main` に直接 push しない。ブランチ名は `(name)/(変更箇所)`（例: `nakai/cards-crud`）。
- PR タイトルとコミットの 1 行目は `<領域>: <日本語の要約>`。領域は `api` / `db` / `worker` / `infra` / `docs`。PR 本文は `.github/pull_request_template.md` を埋め、`Closes #NN` を書く。詳細は README「PR とコミットメッセージの書き方」。
- API の形が変わる PR では、エンドポイントとリクエスト / レスポンスの差分を PR の「変更点」に書く（フロントの型生成に影響する）。
- 層を守る: route（`app/api/routes/`）に SQL を書かず `app/crud/` を経由する。DB の形は `app/models/`、API の形は `app/schemas/` に分ける。新しいモデルは `app/models/__init__.py` で import する。
- 命名: テーブルは複数形スネークケース、モデルは単数形パスカルケース、スキーマは `XxxCreate` / `XxxUpdate` / `XxxRead`、API のパスは複数形ケバブケース。日時は `DateTime(timezone=True)`。
- モデルを変えたら `uv run alembic revision --autogenerate -m "..."` でマイグレーションを作り、生成結果を目で確認する（リネームが削除と追加に変換されることがある）。
- `alembic.ini` には ASCII 以外の文字を書かない（日本語版 Windows で全コマンドが失敗する。テストで検出される）。
- 秘密情報は `.env` に置きコミットしない。新しい環境変数は値を書かずに `.env.example` にキーを追加する。
- 録音・文字起こし・名刺画像・モデルのキャッシュなど、個人情報や大きいバイナリをコミットしない。テストにはダミーのデータを使う。
- 外部の API に音声やテキストを送る実装では、何を・どこへ送るかを PR の「設計メモ / スコープ外」に書く。

## コードの書き方

- 学習目的のプロジェクトなので、コメントと docstring は日本語で、**何をしているかより「なぜそうするのか」**を書く。既存のファイル（`app/core/config.py`、`app/db/engine.py` など）の書き方に合わせる。
- mypy は strict。型注釈を省略しない。
