# Phase 1: 最小の骨組み

FastAPI が起動して `/docs` が表示され、`/health` が応答するところまでを作った記録です。
**DB はまだ触りません。** FastAPI 単体の理解を固めることが目的です。

作成日: 2026-12-01

---

## 1. この Phase で作ったファイル

| ファイル | 役割 |
|---|---|
| `.python-version` | 使う Python のバージョン（3.13）を固定 |
| `pyproject.toml` | 依存ライブラリと Ruff / mypy / pytest の設定 |
| `uv.lock` | 依存ライブラリの厳密なバージョン（自動生成） |
| `.env.example` | 環境変数のテンプレート |
| `app/core/config.py` | 環境変数を型付きで読む |
| `app/schemas/health.py` | `/health` のレスポンスの形 |
| `app/api/routes/health.py` | `/health` エンドポイント |
| `app/api/routes/__init__.py` | 全ルーターを束ねる `api_router` |
| `app/main.py` | FastAPI インスタンスの生成・CORS・ルーター登録 |
| `tests/conftest.py` | テスト用クライアントの準備 |
| `tests/test_health.py` | `/health` のテスト 3 本 |
| `.github/workflows/ci.yml` | CI（Lint・型チェック・テスト） |

---

## 2. 起動すると何が起きるのか

```
$ uv run fastapi dev app/main.py
```

```
① uv が .venv を有効化し、fastapi コマンドを実行
      ↓
② fastapi dev が app/main.py を読み込み、変数 app を探す
      ↓
③ app/main.py の最終行 app = create_app() が実行される
      │
      ├─ get_settings() が .env と環境変数を読み、Settings を作る
      │     → 値の型が違えば ここで ValidationError で停止
      ├─ FastAPI(title=..., version=...) でインスタンスを生成
      ├─ add_middleware(CORSMiddleware, ...) で CORS を設定
      └─ include_router(api_router) で /health を登録
      ↓
④ uvicorn（ASGI サーバー）が app を受け取り、ポート 8000 を listen
      ↓
⑤ リクエストを待つ
```

ポイントは **③ の時点で設定の検証が終わっている**ことです。
設定が間違っていればサーバーは起動すらしません。「起動したのに動かない」状態を避けられます。

---

## 3. 各ファイルの中身

### 3.1 `pyproject.toml` ─ プロジェクトの定義

以前は役割ごとに別ファイルが必要でした。現在は 1 ファイルに集約できます。

| 昔のファイル | 今の書き方 |
|---|---|
| `setup.py` / `requirements.txt` | `[project]` の `dependencies` |
| `.flake8` / `.isort.cfg` | `[tool.ruff]` |
| `mypy.ini` | `[tool.mypy]` |
| `pytest.ini` | `[tool.pytest.ini_options]` |

#### `dependencies` と `dependency-groups` を分ける理由

```toml
dependencies = ["fastapi[standard]>=0.165.0", "pydantic-settings>=2.16.0"]

[dependency-groups]
dev = ["ruff>=0.17.0", "mypy>=2.4.0", "pytest>=9.0.0"]
```

- `dependencies`: 本番でも必要なもの
- `dependency-groups` の `dev`: 開発時だけ必要なもの

分ける理由は、**本番のコンテナイメージに Lint やテストのライブラリを入れないため**です。
イメージが小さくなり、起動も速く、攻撃対象になるコードも減ります。
`uv sync --no-dev` とすると `dev` を除いてインストールできます。

#### `fastapi[standard]` の `[standard]` とは

角かっこは「追加の依存をまとめて入れる」指定（extras）です。`fastapi[standard]` には次が含まれます。

| 入るもの | 用途 |
|---|---|
| uvicorn | ASGI サーバー（実際にポートを開く） |
| fastapi-cli | `fastapi dev` コマンド |
| httpx | テスト用クライアント（`TestClient` が内部で使う） |
| python-multipart | ファイルアップロードの受信（Phase 5 で使う） |
| email-validator | メールアドレスの検証 |

個別に入れる手間がなく、バージョンの組み合わせも FastAPI 側が保証します。

#### バージョンの書き方

`pyproject.toml` には `>=0.165.0`（下限のみ）を書き、**厳密なバージョンは `uv.lock` が持ちます**。

- `pyproject.toml` = 「この範囲なら動くはず」という宣言
- `uv.lock` = 「今回実際にインストールしたのはこれ」という記録

CI で `uv sync --locked` を使うと lock の通りに入るので、
**ローカルと CI で違うバージョンが入る事故**を防げます。`uv.lock` は Git に含めます。

---

### 3.2 `app/core/config.py` ─ 設定の読み込み

```python
class Settings(BaseSettings):
    app_name: str = "Karabinder API"
    environment: Literal["local", "staging", "production"] = "local"
```

`BaseSettings` を継承すると、各フィールドが
**環境変数 → `.env` → デフォルト値** の順に探されます。

#### `Literal` を使う効果（実際に試した結果）

`environment` を `str` ではなく `Literal` にしておくと、打ち間違いが起動時に見つかります。

```bash
ENVIRONMENT=prodcution uv run python -c "from app.core.config import Settings; Settings()"
```

```
ValidationError: 1 validation error for Settings
environment
  Input should be 'local', 'staging' or 'production'
  [type=literal_error, input_value='prodcution', input_type=str]
```

`str` にしていたら、この打ち間違いは**本番で初めて**気づくことになります。

#### `default_factory` を使う理由

```python
cors_origins: list[str] = Field(
    default_factory=lambda: ["http://localhost:8081", "http://localhost:19006"],
)
```

リストのような**変更可能なオブジェクト**をデフォルト値に直接書くと、
全インスタンスが同じリストを共有してしまいます（Python の「可変デフォルト引数」問題）。
`default_factory` に関数を渡すと、呼ばれるたびに新しいリストが作られます。

#### 設定を関数経由で取る理由

```python
@lru_cache
def get_settings() -> Settings:
    return Settings()
```

モジュール直下に `settings = Settings()` と書くと、import した瞬間に `.env` を読みます。
するとテストで設定を差し替えられません。関数にしておけば `Depends(get_settings)` で注入でき、
テストでは `app.dependency_overrides` で別の値に差し替えられます（3.6 参照）。

`@lru_cache` は「引数が同じなら前回の戻り値を返す」キャッシュです。
引数のない関数に付けると実質シングルトンになり、`.env` の読み込みが 1 回で済みます。

---

### 3.3 `app/schemas/health.py` ─ レスポンスの形

```python
class HealthResponse(BaseModel):
    status: Literal["ok"] = Field(description="サーバーが応答できる状態なら 'ok'")
    app_name: str = Field(description="設定されているアプリ名")
    environment: str = Field(description="実行環境（local / staging / production）")
```

このクラスを書くだけで 3 つが同時に決まります。

1. 返る JSON の形（**定義にない項目は返らない**）
2. OpenAPI 仕様のスキーマ（`/docs` に表示され、フロントの型生成に使われる）
3. 戻り値の検証（違う形を返そうとするとサーバー側でエラーになる）

`Field(description=...)` は OpenAPI にそのまま載ります。実際に生成された仕様はこうなりました。

```json
"status": {
  "type": "string",
  "const": "ok",
  "title": "Status",
  "description": "サーバーが応答できる状態なら 'ok'"
}
```

`Literal["ok"]` が OpenAPI の `const: "ok"` に変換されています。
フロント側で型生成すると `status: "ok"` という**リテラル型**になり、他の値を代入できなくなります。

---

### 3.4 `app/api/routes/health.py` ─ エンドポイント

```python
router = APIRouter(tags=["health"])

SettingsDep = Annotated[Settings, Depends(get_settings)]

@router.get("/health")
def health_check(settings: SettingsDep) -> HealthResponse:
    return HealthResponse(status="ok", app_name=settings.app_name, environment=settings.environment)
```

#### `Annotated[型, Depends(関数)]` の意味

「この引数には `get_settings()` の戻り値を入れてほしい」という指示です。
型エイリアス（`SettingsDep`）にしておけば、複数のエンドポイントで同じ記述を繰り返さずに済みます。

従来は `settings: Settings = Depends(get_settings)` と書きましたが、現在は `Annotated` 推奨です。
デフォルト値の位置を占領しないため、**引数の順序の制約がなくなる**のが理由です。

#### 戻り値の型ヒントだけで済む

`@router.get("/health", response_model=HealthResponse)` と書く必要はありません。
`-> HealthResponse` という型ヒントから FastAPI が判断します。
型を書くこと＝仕様を書くことになる、という FastAPI の設計思想がここに出ています。

#### なぜ `/health` を作るのか

- 開発中に「サーバーは起動しているか」「設定は読めているか」を 1 回で確認できる
- ホスティング環境のヘルスチェックの宛先になる（応答しないコンテナを自動再起動する仕組みが叩く）
- **DB や外部サービスに依存しない**ので、アプリ本体だけを切り分けて確認できる

---

### 3.5 `app/main.py` ─ 入口

#### アプリケーションファクトリ（`create_app()`）にした理由

```python
def create_app() -> FastAPI:
    ...
    return app

app = create_app()
```

モジュール直下で 1 個だけ作ると、あるテストで入れた `dependency_overrides` が
次のテストにも残り、**テストの実行順で結果が変わる**事故が起きます。
関数にしておけば、テストごとに独立したアプリを作れます。

最終行の `app = create_app()` は `uvicorn` が探す変数です（`app.main:app` の後半の `app`）。

#### CORS とは何をしているのか

ブラウザは「表示中のページと違うオリジン（スキーム + ホスト + ポート）への通信」を既定で拒否します。
Expo Web（`localhost:8081`）から API（`localhost:8000`）を叩くと、**ポートが違うので別オリジン**です。
サーバー側が「このオリジンからは許可する」というヘッダを返す必要があり、それを行うのが `CORSMiddleware` です。

`add_middleware` は全リクエストの前後に処理を挟む仕組みです。認証やログもここに足せます。

> スマホの Expo アプリ（ネイティブ）はブラウザではないので CORS の制約を受けません。
> CORS が必要なのは Expo Web とブラウザの `/docs` から叩く場合です。

---

### 3.6 `tests/` ─ テスト

#### `conftest.py` とフィクスチャ

`conftest.py` は pytest が自動で読み込む特殊なファイルです。
ここで定義した**フィクスチャ**は、テスト関数の引数名に書くだけで受け取れます（import 不要）。

```python
@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as test_client:
        yield test_client
```

`TestClient` は内部で httpx を使い、**実際にサーバーを起動せずに**アプリへ直接リクエストを渡します。

| | TestClient | 本物のサーバーを起動 |
|---|---|---|
| 速さ | ◎（3 テストで 0.04 秒） | △ 起動待ちが必要 |
| ポートの衝突 | 起きない | 起きる |
| CI での扱い | そのまま動く | 起動待ちの処理が必要 |

`with` で囲むのは、アプリの起動処理・終了処理（lifespan）を実行させるためです。
Phase 2 で DB 接続プールの初期化を入れると、`with` の有無で挙動が変わります。

`yield` より前が前準備、後ろが後片付けです。テストが失敗しても後片付けは必ず実行されます。

#### 依存の差し替えテスト（これが依存性注入の価値）

```python
app = create_app()
app.dependency_overrides[get_settings] = lambda: Settings(
    app_name="テスト用アプリ", environment="staging",
)
```

`.env` を書き換えずに、設定が変わったときの挙動をテストできます。
**Phase 2 以降では、この仕組みで `get_db` を「テスト用 DB を返す関数」に差し替えます。**
依存性注入を使う最大の利点がこれです。

#### OpenAPI のテスト

```python
schema = client.get("/openapi.json").json()
assert "/health" in schema["paths"]
```

フロントはこの仕様から TypeScript の型を生成するので、
**エンドポイントが仕様に載らない状態**に気づけるよう、テストで固定しています。

---

### 3.7 `.github/workflows/ci.yml` ─ CI

| ステップ | コマンド |
|---|---|
| Lint | `uv run ruff check .` |
| フォーマット確認 | `uv run ruff format --check .` |
| 型チェック | `uv run mypy app` |
| テスト | `uv run pytest` |

`actions/setup-python` は使いません。**uv が `.python-version` を読んで Python 本体を用意する**ためです。

`uv sync --locked` は「`uv.lock` の通りにインストールし、lock を更新しない」指定です。
`pyproject.toml` と `uv.lock` がずれていると**ここで失敗する**ので、
lock の更新忘れをコミット前に発見できます。

---

## 4. 詰まった点と対処（3 件）

実際に動かしてみて発生した問題です。同じことが起きたときの参照用に残します。

### 4.1 Ruff が日本語の全角括弧を警告する（50 件）

```
RUF002 Docstring contains ambiguous `（` (FULLWIDTH LEFT PARENTHESIS).
Did you mean `(` (LEFT PARENTHESIS)?
```

`RUF001`〜`RUF003` は「半角と紛らわしい全角文字」を警告するルールです。
英語圏のコードに全角文字が混入する事故を防ぐためのものですが、
**このプロジェクトは日本語でコメントを書くので全角括弧は意図的**です。

→ `pyproject.toml` の `[tool.ruff.lint]` で `ignore = ["RUF001", "RUF002", "RUF003"]` に設定。

### 4.2 `ruff format` が Markdown のコードブロックを整形しようとする

```
unformatted: File would be reformatted --> docs/01-fastapi.md:31:40
```

Ruff は Markdown 内の Python コードブロックも整形対象にします。
ドキュメントのコードは**説明のために省略した断片**なので、整形されると説明が崩れます。

→ `[tool.ruff]` で `exclude = ["docs"]` を設定。

### 4.3 pytest から `app` を import できない

```
ModuleNotFoundError: No module named 'app'
```

原因は、`pyproject.toml` に `[build-system]` を書いていないため、
uv が `app` パッケージを仮想環境に**インストールしない**ことです
（アプリはインストール不要なので、その方が速い）。
`fastapi dev` は起動時にカレントディレクトリを `sys.path` に加えるので動きますが、
pytest は加えません。

| 解決策 | 評価 |
|---|---|
| `[tool.pytest.ini_options]` に `pythonpath = ["."]` | ◎ 1 行。公式も案内している |
| `tests/__init__.py` を置く | △ テスト間でモジュール名が衝突しやすい |
| `[build-system]` を書いて editable インストール | △ ライブラリ扱いになり設定が増える |

→ `pythonpath = ["."]` を設定。

---

## 5. 動作確認の結果

```bash
uv sync                      # 依存のインストール
uv run ruff check .          # All checks passed!
uv run ruff format --check . # 18 files already formatted
uv run mypy app              # Success: no issues found in 14 source files
uv run pytest                # 3 passed in 0.04s
```

サーバーを起動して確認した結果:

| 確認 | 結果 |
|---|---|
| `GET /health` | `{"status":"ok","app_name":"Karabinder API","environment":"local"}` / 200 |
| `GET /docs` | 200（Swagger UI が表示される） |
| `GET /openapi.json` | `paths` に `/health` があり、`HealthResponse` のスキーマに日本語の説明が入っている |
| 存在しないパス | `{"detail":"Not Found"}` / 404（FastAPI が自動で返す） |
| `ENVIRONMENT=prodcution` | `ValidationError`（起動前に停止する） |

---

## 6. この Phase で学んだこと

- **型を書くことが仕様を書くこと**。`-> HealthResponse` だけでレスポンスの整形と OpenAPI 生成が済む。
- **設定は起動時に検証する**。`Literal` と pydantic-settings で、打ち間違いを起動前に落とせる。
- **依存性注入はテストのためにある**。`Depends` にしておくと `dependency_overrides` で差し替えられる。
- **アプリは関数で組み立てる**。テストごとに独立したインスタンスを作れる。
- **lock ファイルで再現性を担保する**。`pyproject.toml` は範囲、`uv.lock` は実際のバージョン。

---

## 次のステップ（Phase 2）

| やること | 完了条件 |
|---|---|
| `docker-compose.yml`（PostgreSQL + pgvector、Redis） | `docker compose up -d` で DB が起動する |
| `app/db/`（`base.py` / `engine.py` / `session.py`） | `get_db` が Depends で注入できる |
| Alembic の初期化と設定 | `alembic/env.py` が `app` の設定とモデルを読む |
| `Card` モデルと最初のマイグレーション | `alembic upgrade head` で `cards` テーブルができる |

学べること: SQLAlchemy 2.0 のモデル定義、マイグレーションの仕組み、接続プール。

---

## 付録: `/docs`（Swagger UI）の読み方

`/docs` で「Try it out」→「Execute」を押すと、**実際に HTTP リクエストがサーバーへ送られます**。
押した瞬間にサーバーのログに 1 行増えます。

```
127.0.0.1:57543 - "GET /health HTTP/1.1" 200 OK
```

### 表示される項目

#### Curl

```bash
curl -X 'GET' \
  'http://127.0.0.1:8000/health' \
  -H 'accept: application/json'
```

curl はコマンドラインから HTTP リクエストを送るツール。
「今送ったリクエストをコマンドで書くとこうなる」という表示。

| 部分 | 意味 |
|---|---|
| `-X 'GET'` | HTTP メソッド。取得は GET、作成は POST、更新は PATCH、削除は DELETE |
| `'http://...'` | 宛先の URL |
| `-H 'accept: application/json'` | リクエストヘッダ。「JSON で返してほしい」という希望 |
| `\` | 行の継続（1 行で書いてもよい） |

何の役に立つか: ブラウザを使わずに同じ確認ができる。不具合の報告時に言葉より正確に伝わる。
CI やスクリプトからの疎通確認にも同じ形を使う。

> PowerShell では `curl` が `Invoke-WebRequest` の別名になっている場合がある。
> 動かないときは `curl.exe` と書く。

#### Code（HTTP ステータスコード）

| コード | 意味 | いつ返すか |
|---|---|---|
| 200 OK | 成功 | 取得・更新が成功した |
| 201 Created | 作成成功 | `POST /cards` で名刺を登録した |
| 204 No Content | 成功・本文なし | `DELETE /cards/{id}` で削除した |
| 404 Not Found | 見つからない | 存在しない ID を指定した |
| 422 Unprocessable Entity | 入力が不正 | 必須項目が無い・型が違う（FastAPI が自動で返す） |
| 500 Internal Server Error | サーバー側の不具合 | コードが例外を投げた |

#### Response body

`app/api/routes/health.py` の `return HealthResponse(...)` が JSON に変換されたもの。
`app/schemas/health.py` に書いた項目だけが出る（書いていない項目は返そうとしても出ない）。

#### Response headers

`server: uvicorn` が、実際に応答しているのが ASGI サーバーであることを示す。
FastAPI はルールを提供しているだけで、通信しているのは uvicorn。

#### 下部の Responses の表

これは実際の通信結果ではなく、**OpenAPI 仕様に書かれた「返ると約束されている形」**。
`app/schemas/health.py` の `Field(description=...)` がそのまま表示されている。
つまりスキーマに説明を書くと、フロント担当が読むドキュメントになる。

### 仕組み

```
app/schemas/health.py（Pydantic のクラス）
        ↓ FastAPI が自動生成
/openapi.json（API 仕様の JSON）
        ↓ Swagger UI が読み込んで画面を組み立てる
/docs（Try it out のある画面）
```

`/docs` は静的なドキュメントではなく、`/openapi.json` を読んで動的に組み立てられた画面。
新しいエンドポイントを追加すれば、何も書かなくても `/docs` に増える。

「Execute」はブラウザから本物のリクエストを送るため、`app/main.py` で CORS を設定する必要がある。

### Phase 3 以降での見え方

`POST /cards` を作ると、「Try it out」でリクエストボディの入力欄が現れる。
初期値は `CardCreate` スキーマから自動生成されたサンプル。
`name` を消して Execute すると、422 と「どの項目がなぜ駄目か」を説明する JSON が返る。
この検証コードを自分で書かなくてよいのが FastAPI + Pydantic の利点。
