# 仕様: オブジェクトストレージ（S3 互換）

| 項目 | 内容 |
|---|---|
| 対象 Issue | #18 S3互換ストレージ（RustFS）をローカルに追加する |
| 状態 | 実装済み（PR #41） |
| 作成日 | 2026-12-08 |
| 関連 | 学習ドキュメント [07-storage.md](../07-storage.md)（方式を選んだ理由）、#19（名刺画像のアップロード）、#20（録音のアップロード）、#22（本番のストレージの選定） |

この仕様は、実装・テスト・レビューの基準です。方式の選定理由は学習ドキュメントに書き、ここには書きません。
表記（必須・推奨、要件 ID）は [specs/README.md](./README.md) に従います。

---

## 1. 範囲

### 1.1 この仕様に含むもの

- ローカル開発用の S3 互換ストレージ（RustFS）を `docker-compose.yml` で起動する
- ストレージへの接続設定
- アプリからオブジェクトを置く・取り出す・消すための関数（`app/core/storage.py`）
- バケットを作るコマンド
- CI でストレージを使うテストを動かす

### 1.2 この仕様に含まないもの

| 項目 | 扱い |
|---|---|
| 画像・音声を受け取る API、オブジェクトのキーの決め方、DB に何を保存するか | #19、#20 |
| 署名付き URL（クライアントが直接ダウンロード・アップロードする URL） | #19 |
| 本番のストレージ | #22、#23 |

---

## 2. 用語

| 用語 | 意味 |
|---|---|
| バケット | オブジェクトを入れる入れ物。このアプリでは 1 つだけ使う |
| オブジェクト | 保存する 1 つのファイル（バイト列と Content-Type） |
| キー | バケットの中でオブジェクトを指す名前（例: `cards/42/image.jpg`）。フォルダーのように `/` を含められるが、実際には階層は無い |

---

## 3. ローカルのストレージ（docker-compose）

| 項目 | 値 |
|---|---|
| サービス名 | `storage` |
| イメージ | `rustfs/rustfs:1.0.7`（版を固定する） |
| ポート | `9000`（S3 API）、`9001`（管理画面） |
| アクセスキー / シークレットキー | `karabinder` / `karabinder-local-storage-secret`（ローカル専用の値） |
| データ | 名前付き volume `storagedata` を `/data` にマウント |
| ヘルスチェック | `curl -fsS http://127.0.0.1:9000/health` |

- **STG-01** `docker compose up -d` で PostgreSQL と一緒に起動する。
- **STG-02** イメージは `latest` ではなく版を固定する（開発者ごと・CI で同じものを使うため）。

---

## 4. 設定値

| 環境変数 | 型 | 既定値 | 規則 |
|---|---|---|---|
| `STORAGE_ENDPOINT_URL` | string | `http://localhost:9000` | S3 API の URL |
| `STORAGE_ACCESS_KEY` | string | `karabinder` | |
| `STORAGE_SECRET_KEY` | string | `karabinder-local-storage-secret` | `ENVIRONMENT` が `local` 以外のときは**既定値のままにできない** |
| `STORAGE_BUCKET` | string | `karabinder` | S3 のバケット名の規則（3〜63 文字、英小文字・数字・`-`、先頭と末尾は英小文字か数字） |
| `STORAGE_REGION` | string | `us-east-1` | S3 の署名に使う。RustFS では値を問わない |

- **STG-03** `ENVIRONMENT` が `local` 以外で `STORAGE_SECRET_KEY` が既定値のままなら、アプリは起動時に設定の検証エラーで止まる（AUTH-18 と同じ考え方）。
- **STG-04** `.env.example` に 5 つのキーを追加する。`STORAGE_SECRET_KEY` には値を書かない（空ならローカルの既定値が使われる）。
- 名前を `RUSTFS_` や `S3_` ではなく `STORAGE_` で始めるのは、本番で別の S3 互換サービスに替えても名前を変えずに済むようにするため。

---

## 5. アプリのインターフェース（`app/core/storage.py`）

| 名前 | 内容 |
|---|---|
| `put_object(key: str, data: bytes, *, content_type: str) -> None` | オブジェクトを置く。同じキーがあれば上書きする |
| `get_object(key: str) -> StoredObject` | オブジェクトを取り出す。無ければ `ObjectNotFoundError` |
| `delete_object(key: str) -> None` | オブジェクトを消す。無くてもエラーにしない |
| `ensure_bucket() -> bool` | バケットが無ければ作る。あれば何もしない。作った場合は `True` |
| `get_client(settings) -> S3Client` | 設定に合った S3 のクライアントを返す（STG-07 の使い回しをする）。上の関数で足りない操作（テストの後片付けの一覧取得など）に使う |
| `StoredObject` | `data: bytes`、`content_type: str` を持つ、変更できないデータクラス |
| `ObjectNotFoundError` | キーのオブジェクトが無いことを表す例外 |

- **STG-05** どの関数も、省略可能な引数 `settings: Settings | None` を受け取る（省略時は `get_settings()`）。テストでバケットを替えるため。
- **STG-06** `app/core/storage.py` は FastAPI に依存しない（worker からも使うため）。
- **STG-07** S3 のクライアントは、接続先・鍵・リージョンの組ごとに 1 つだけ作って使い回す（作るたびに接続の準備が走るため）。
- **STG-08** クライアントは次の設定で作る。
  - アドレスの形式: パス形式（`http://localhost:9000/<バケット>/<キー>`）
  - 署名: Signature Version 4
  - タイムアウト: 接続 5 秒、読み込み 30 秒
  - 再試行: 最大 3 回（botocore の standard モード）
- **STG-09** `ObjectNotFoundError` 以外の失敗（接続できない、認証の誤り など）は、botocore の例外をそのまま送出する。呼び出し側が 503 などに変える。
- **STG-10** オブジェクトの中身（バイト列）と認証情報をログに出さない。キーはログに出してよい。

### 5.1 バケットを作るコマンド

```bash
uv run python -m app.core.storage
```

- **STG-11** `ensure_bucket()` を呼び、作成したか既にあったかを 1 行で表示する。何度実行しても結果は同じ。
- README のセットアップ手順（マイグレーションの適用の次）に追加する。

---

## 6. CI

- **STG-12** `.github/workflows/ci.yml` に、§3 と同じイメージ・認証情報の `storage` サービスを追加し、ヘルスチェックが通るまで待つ。
- 接続先は既定値（`http://localhost:9000`）のままで使えるようにする。

---

## 7. テスト（受け入れ条件）

本物の RustFS に接続して確認する（DB と同じく、モックしない）。
テストは専用のバケット `karabinder-test` を使い、テストで置いたオブジェクトは終了時に消す。開発用のバケットを汚さないため。

| ID | 内容 | 確認する要件 |
|---|---|---|
| T-01 | `put_object` で置いたオブジェクトを `get_object` で取り出すと、バイト列と Content-Type が一致する | §5 |
| T-02 | 同じキーに `put_object` すると上書きされる | §5 |
| T-03 | 無いキーの `get_object` は `ObjectNotFoundError` | §5 |
| T-04 | `delete_object` の後の `get_object` は `ObjectNotFoundError`。無いキーの `delete_object` はエラーにならない | §5 |
| T-05 | `ensure_bucket` を 2 回呼んでもエラーにならず、バケットが存在する | STG-11 |
| T-06 | 日本語や `/` を含むキー、空のバイト列も扱える | §5 |
| T-07 | `ENVIRONMENT=production` で `STORAGE_SECRET_KEY` が既定値なら設定の検証エラー。空の環境変数は既定値になる | STG-03, STG-04 |
| T-08 | 接続先に何も無い場合、`ObjectNotFoundError` ではなく接続のエラーになる | STG-09 |

あわせて、CI と同じチェックがすべて通ること。

---

## 8. 実装の構成

| ファイル | 内容 |
|---|---|
| `docker-compose.yml` | `storage` サービスと `storagedata` volume |
| `.github/workflows/ci.yml` | `storage` サービス |
| `app/core/config.py` | §4 の設定と STG-03 の検証 |
| `app/core/storage.py`（新規） | §5 |
| `.env.example` | §4 のキー |
| `pyproject.toml` / `uv.lock` | `boto3`、開発用に `types-boto3[s3]`（mypy の strict で型を付けるため） |
| `tests/conftest.py` | テスト用のバケットを用意し、置いたオブジェクトを消すフィクスチャ |
| `tests/test_storage.py`（新規） | §7 |
| `README.md` | セットアップ手順にストレージの起動確認とバケットの作成を追加 |

---

## 9. 変更履歴

| 日付 | 内容 |
|---|---|
| 2026-12-08 | 初版 |
| 2026-12-08 | 実装に合わせて修正: `ensure_bucket` は作ったかどうかを返す、`get_client` を公開、クライアントは接続先・鍵・リージョンの組で使い回す |
