# 仕様: ユーザー登録とログイン（認証）

| 項目 | 内容 |
|---|---|
| 対象 Issue | #16 ユーザー登録とログインを追加する |
| 状態 | 実装済み（PR #39） |
| 作成日 | 2026-12-08 |
| 関連 | 学習ドキュメント [06-auth.md](../06-auth.md)（方式を選んだ理由）、#17（ユーザーごとのデータ分離） |

この仕様は、実装・テスト・レビューの基準です。方式の選定理由は学習ドキュメントに書き、ここには書きません。

---

## 0. 表記

- 「〜する」「〜しない」「〜を返す」と書いた項目は**必須**の要件です。
- 「推奨」と書いた項目は、守らない場合に PR で理由を説明します。
- 要件には ID（`AUTH-xx`）を付け、テスト（§9）と PR から参照します。
- 「メールアドレスの正規化」は §4.1 の処理を指します。

---

## 1. 範囲

### 1.1 この仕様に含むもの

- ユーザーの登録（`POST /auth/register`）
- ログインとアクセストークンの発行（`POST /auth/login`）
- アクセストークンの検証と、ログイン中のユーザーの取得（`GET /users/me`、依存関係 `get_current_user`）
- `users` テーブル
- 認証に関する設定値

### 1.2 この仕様に含まないもの

| 項目 | 扱い |
|---|---|
| 名刺・会話記録をユーザーごとに分ける（認可） | #17 |
| リフレッシュトークン | follow-up |
| ログアウト・トークンの失効 | follow-up（Redis（#21）の後に検討） |
| パスワードの変更・再設定、メールアドレスの確認 | follow-up |
| ログイン試行の回数制限 | follow-up（本番デプロイ（#23）の前に必須） |
| パスワードハッシュのパラメーター変更時の再ハッシュ | follow-up |
| ユーザーの削除・退会 | follow-up |
| 組織・チーム | 対象外 |

---

## 2. 用語

| 用語 | 意味 |
|---|---|
| アクセストークン | ログインに成功すると発行される JWT。以降のリクエストで `Authorization: Bearer <token>` として送る |
| 正規化済みメールアドレス | §4.1 の処理をした後のメールアドレス。保存と検索には必ずこれを使う |
| ダミーハッシュ | 存在しないユーザーでログインされたときに照合に使う、固定のパスワードハッシュ（§6.3） |

---

## 3. データモデル

### 3.1 `users` テーブル

| 列 | 型 | NULL | 既定値 | 制約 |
|---|---|---|---|---|
| `id` | `INTEGER`（identity） | 不可 | 自動採番 | 主キー `pk_users` |
| `email` | `VARCHAR(255)` | 不可 | なし | 一意インデックス `ix_users_email` |
| `hashed_password` | `VARCHAR(255)` | 不可 | なし | |
| `created_at` | `TIMESTAMPTZ` | 不可 | `now()` | |
| `updated_at` | `TIMESTAMPTZ` | 不可 | `now()`（更新時も `now()`） | |

- **AUTH-01** `email` には正規化済みメールアドレスだけを保存する。
- **AUTH-02** `hashed_password` には §6.1 の形式のハッシュだけを保存する。平文のパスワードはどの列にも保存しない。
- **AUTH-03** `email` の重複は DB の一意インデックスで防ぐ。アプリ側の事前確認だけに頼らない。

### 3.2 マイグレーション

- **AUTH-04** `users` テーブルと `ix_users_email` を作るマイグレーションを 1 つ追加する。`downgrade()` で両方を削除できる。
- 適用後、`alembic check` が差分なしで成功する。

### 3.3 モデル

- クラス名は `User`、ファイルは `app/models/user.py`。`app/models/__init__.py` で import し `__all__` に加える。

---

## 4. 入力の検証と正規化

### 4.1 メールアドレス

次の順に処理する。

1. 前後の空白を取り除く。
2. 全体を小文字にする。
3. `email-validator` で形式を検証する（実在確認・DNS の問い合わせはしない）。
4. 255 文字を超える場合は不正とする。

- **AUTH-05** 登録とログインの両方で、同じ正規化をしてから保存・検索する。
  例: `" Taro@Example.COM "` で登録したユーザーは、`taro@example.com` でログインできる。

### 4.2 パスワード

| 条件 | 値 |
|---|---|
| 最小の長さ | 8 文字 |
| 最大の長さ | 128 文字 |
| 長さの数え方 | Unicode のコードポイント数（Python の `len()`） |
| 使える文字 | 制限なし（空白・記号・日本語を含めてよい） |
| 前後の空白 | 取り除かない（入力どおりに扱う） |

- **AUTH-06** 登録時、上の条件を満たさないパスワードは 422 で拒否する。
- **AUTH-07** ログイン時、128 文字を超えるパスワードはハッシュの照合をせずに 401 を返す（§5.2）。長い入力によるハッシュ計算の負荷を防ぐため。

---

## 5. API

### 5.0 共通

- 日時は ISO 8601 形式・タイムゾーン付き（例: `2026-12-08T03:15:00.123456Z`）で返す。
- 401 を返すときは、ヘッダー `WWW-Authenticate: Bearer` を付ける（RFC 6750）。
- エラーの本文は FastAPI の既定の形 `{"detail": ...}` とする。**フロントはエラーの種類を `detail` の文言ではなくステータスコードで判定する**（文言は変わりうる）。
- 422 の本文は FastAPI の既定の検証エラーの形とする。

### 5.1 `POST /auth/register` ユーザー登録

**リクエスト**

- `Content-Type: application/json`
- 認証: 不要

```json
{
  "email": "taro@example.com",
  "password": "correct horse battery staple"
}
```

| フィールド | 型 | 必須 | 規則 |
|---|---|---|---|
| `email` | string | ○ | §4.1 |
| `password` | string | ○ | §4.2 |

**レスポンス**

| 状況 | ステータス | 本文 |
|---|---|---|
| 登録できた | **201** | `UserRead`（§5.4） |
| 正規化済みメールアドレスが登録済み | **409** | `{"detail": "このメールアドレスは既に登録されています"}` |
| 形式・長さの誤り、フィールドの不足 | **422** | 検証エラー |

- **AUTH-08** 登録に成功しても、アクセストークンは返さない（ログインは `POST /auth/login` で行う）。
- **AUTH-09** 同じメールアドレスで同時に登録されても、ユーザーは 1 件だけ作られ、他は 409 になる（DB の一意制約違反を 409 に変換する）。

### 5.2 `POST /auth/login` ログイン

**リクエスト**

- `Content-Type: application/x-www-form-urlencoded`
- 認証: 不要
- OAuth2 の Resource Owner Password Credentials Grant（RFC 6749 §4.3）の形に従う。

```
username=taro%40example.com&password=correct+horse+battery+staple
```

| フィールド | 必須 | 規則 |
|---|---|---|
| `username` | ○ | **メールアドレスを入れる**。§4.1 の正規化をしてから検索する（形式の検証で 422 にはしない。不正な形式は「該当ユーザーなし」として扱う） |
| `password` | ○ | §4.2 の最大長を超える場合は照合せずに 401 |
| `grant_type` | 任意 | 送る場合は `password` |
| `scope` / `client_id` / `client_secret` | 任意 | 無視する |

**レスポンス**

| 状況 | ステータス | 本文 |
|---|---|---|
| 認証できた | **200** | `Token`（下記） |
| ユーザーが存在しない、パスワードが違う、パスワードが長すぎる | **401** | `{"detail": "メールアドレスまたはパスワードが正しくありません"}` |
| `username` または `password` が無い | **422** | 検証エラー |

```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "token_type": "bearer",
  "expires_in": 604800
}
```

| フィールド | 型 | 内容 |
|---|---|---|
| `access_token` | string | §6.2 の JWT |
| `token_type` | `"bearer"` | 固定 |
| `expires_in` | integer | トークンの有効期間（秒）。`ACCESS_TOKEN_EXPIRE_MINUTES × 60` |

- **AUTH-10** 401 の本文とヘッダーは、ユーザーが存在しない場合とパスワードが違う場合で**完全に同じ**にする。
- **AUTH-11** ユーザーが存在しない場合も、ダミーハッシュ（§6.3）との照合を行ってから 401 を返す。応答時間の差で登録の有無が分からないようにするため。
- **AUTH-12** レスポンスにヘッダー `Cache-Control: no-store` を付ける（RFC 6749 §5.1。トークンが中継のキャッシュに残らないようにする）。

### 5.3 `GET /users/me` ログイン中のユーザー

**リクエスト**

- 認証: 必須（`Authorization: Bearer <access_token>`）

**レスポンス**

| 状況 | ステータス | 本文 |
|---|---|---|
| トークンが有効 | **200** | `UserRead`（§5.4） |
| `Authorization` ヘッダーが無い、または `Bearer` で始まらない | **401** | `{"detail": "Not authenticated"}`（FastAPI の既定） |
| トークンが不正（§6.2 の検証に失敗、ユーザーが存在しない） | **401** | `{"detail": "認証情報を確認できませんでした"}` |

- **AUTH-13** トークンが不正な場合は、失敗の理由（期限切れ・署名の誤り・ユーザーなし など）をレスポンスで区別しない。

### 5.4 スキーマ

`app/schemas/user.py`

| スキーマ | フィールド | 用途 |
|---|---|---|
| `UserCreate` | `email: EmailStr`、`password: str`（8〜128 文字） | `POST /auth/register` の入力 |
| `UserRead` | `id: int`、`email: str`、`created_at: datetime` | ユーザー情報の出力 |

`app/schemas/auth.py`

| スキーマ | フィールド | 用途 |
|---|---|---|
| `Token` | `access_token: str`、`token_type: Literal["bearer"]`、`expires_in: int` | `POST /auth/login` の出力 |

- **AUTH-14** どのレスポンスにも `hashed_password` とパスワードを含めない（`UserRead` に定義しないことで保証する）。

### 5.5 OpenAPI

- `/auth/register` と `/auth/login` はタグ `auth`、`/users/me` はタグ `users` に入れる。
- セキュリティスキームとして `OAuth2PasswordBearer`（`tokenUrl` は `/auth/login`）を定義する。これにより `/docs` の Authorize ボタンでログインできる。
- 各スキーマのフィールドに `description` を書く（フロントの型生成と `/docs` の説明になる）。

---

## 6. パスワードハッシュとトークン

### 6.1 パスワードハッシュ

| 項目 | 値 |
|---|---|
| アルゴリズム | Argon2id |
| ライブラリ | `pwdlib[argon2]`（内部で `argon2-cffi` を使う） |
| パラメーター | `argon2-cffi` の既定値（RFC 9106 の低メモリ向け推奨: 時間コスト 3、メモリ 64 MiB、並列度 4） |
| 保存形式 | PHC 文字列形式（`$argon2id$v=19$m=65536,t=3,p=4$<salt>$<hash>`） |
| ソルト | ハッシュごとにライブラリがランダムに生成する |

- **AUTH-15** パスワードの照合は、ライブラリの照合関数で行う（文字列の `==` で比べない）。

### 6.2 アクセストークン（JWT）

| 項目 | 値 |
|---|---|
| 形式 | JWS Compact Serialization（RFC 7519） |
| 署名アルゴリズム | `HS256` のみ |
| 署名鍵 | 設定値 `JWT_SECRET_KEY`（§7） |
| ライブラリ | `PyJWT` |

ヘッダー

```json
{"alg": "HS256", "typ": "JWT"}
```

クレーム

| クレーム | 型 | 値 |
|---|---|---|
| `sub` | string | ユーザーの `id` を 10 進数の文字列にしたもの（例: `"42"`） |
| `iat` | integer | 発行時刻（UNIX 秒、UTC） |
| `exp` | integer | `iat + ACCESS_TOKEN_EXPIRE_MINUTES × 60` |

- **AUTH-16** ペイロードにメールアドレス・パスワードなど個人情報を入れない（ペイロードは誰でも読めるため）。

検証の手順（`get_current_user`）。どれか 1 つでも失敗したら 401（§5.3）とする。

1. 署名を `JWT_SECRET_KEY` で検証する。**受け入れるアルゴリズムは `HS256` だけ**とする（`alg: none` や他のアルゴリズムを拒否する）。
2. `exp`・`iat`・`sub` があることを確かめる。
3. `exp` が現在時刻より後であることを確かめる（猶予は設けない）。
4. `sub` が正の整数を表す文字列であることを確かめる。
5. `sub` の `id` を持つユーザーが `users` に存在することを確かめる。

- **AUTH-17** 上の検証は `app/api/deps.py` の `get_current_user` に 1 か所だけ実装し、ログインが必要なエンドポイントは `CurrentUser` 型の引数で受け取る。

### 6.3 ダミーハッシュ

- アプリの起動時（またはモジュールの読み込み時）に、ランダムな文字列を §6.1 の方式でハッシュ化して保持する。
- 存在しないユーザーでのログインでは、入力されたパスワードをこのハッシュと照合し、結果にかかわらず 401 を返す。

---

## 7. 設定値

| 環境変数 | 型 | 既定値 | 規則 |
|---|---|---|---|
| `JWT_SECRET_KEY` | string | ローカル開発用の固定値 | 32 文字以上。`ENVIRONMENT` が `local` 以外のときは**既定値のままにできない** |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | integer | `10080`（7 日） | 1 以上 43200（30 日）以下 |

- 環境変数が空（`JWT_SECRET_KEY=` のように値が無い）の場合は、未設定として既定値を使う。`.env.example` をコピーしただけの `.env` でもローカルで起動できるようにするため。

- **AUTH-18** `ENVIRONMENT` が `local` 以外で `JWT_SECRET_KEY` が既定値のまま、または 32 文字未満の場合、アプリは**起動時に設定の検証エラーで停止する**。
- **AUTH-19** `.env.example` に 2 つのキーを追加する。`JWT_SECRET_KEY` には値を書かず、生成方法（`openssl rand -hex 32`）をコメントで示す。
- 署名アルゴリズムは設定で変えられないようにする（コードで `HS256` に固定する）。

---

## 8. セキュリティとログ

- **AUTH-20** パスワード（平文・ハッシュ）とアクセストークンをログに出力しない。例外のメッセージにも含めない。
- **AUTH-21** 登録とログインはどちらも HTTPS 経由で使う前提とする（ローカル開発を除く）。HTTPS の終端はデプロイ先で行う（#23）。
- 個人情報（メールアドレス）を外部のサービスに送らない。

---

## 9. テスト（受け入れ条件）

すべて pytest で、本物の PostgreSQL に接続して確認する。テストごとに DB の変更をロールバックし、テストの順序や回数に結果が左右されないようにする。

| ID | 内容 | 確認する要件 |
|---|---|---|
| T-01 | 正しい入力で登録すると 201 と `UserRead` が返り、本文に `hashed_password` と `password` が無い | AUTH-08, 14 |
| T-02 | 大文字や前後の空白を含むメールアドレスで登録すると、小文字・空白なしで保存される | AUTH-01, 05 |
| T-03 | 同じメールアドレス（大文字小文字だけが違う場合を含む）で 2 回目の登録をすると 409 | AUTH-03, 05 |
| T-04 | パスワードが 7 文字・129 文字だと 422、8 文字・128 文字だと 201 | AUTH-06 |
| T-05 | メールアドレスの形式が不正だと 422 | §4.1 |
| T-06 | DB に保存された `hashed_password` が `$argon2id$` で始まり、平文と一致しない | AUTH-02, §6.1 |
| T-07 | 正しい資格情報でログインすると 200、`token_type` が `bearer`、`expires_in` が設定どおり、`Cache-Control: no-store` が付く | §5.2, AUTH-12 |
| T-08 | 登録時と大文字小文字が違うメールアドレスでもログインできる | AUTH-05 |
| T-09 | パスワード違いと存在しないユーザーで、ステータス・本文・`WWW-Authenticate` が完全に同じ 401 | AUTH-10 |
| T-10 | 存在しないユーザーでのログインでもパスワードの照合が呼ばれる | AUTH-11 |
| T-11 | 129 文字のパスワードでのログインは、照合を呼ばずに 401 | AUTH-07 |
| T-12 | 発行したトークンのペイロードが `sub`・`iat`・`exp` だけを持ち、`exp - iat` が設定どおり | §6.2, AUTH-16 |
| T-13 | 有効なトークンで `GET /users/me` が 200 とログインしたユーザーを返す | §5.3 |
| T-14 | `GET /users/me` が次の場合にすべて 401: ヘッダーなし、期限切れ、署名の誤り、`alg: none`、`sub` なし、`sub` が整数でない、存在しないユーザー | §6.2, AUTH-13 |
| T-15 | `ENVIRONMENT=production` で `JWT_SECRET_KEY` が既定値または 32 文字未満なら、`Settings` の生成が検証エラーになる | AUTH-18 |
| T-16 | OpenAPI に 3 つのパスと `OAuth2PasswordBearer` のセキュリティスキームが載っている | §5.5 |

あわせて、CI と同じチェック（`ruff check`、`ruff format --check`、`mypy app`、`alembic upgrade head`、`alembic check`、`pytest`）がすべて通ること。

---

## 10. 実装の構成

| ファイル | 内容 |
|---|---|
| `app/core/security.py`（新規） | `hash_password(password) -> str`、`verify_password(password, hashed) -> bool`、`dummy_password_hash() -> str`（§6.3）、`create_access_token(user_id) -> str`、`decode_access_token(token) -> int`（失敗時は `InvalidAccessTokenError`）、パスワードの長さの定数 |
| `app/core/config.py` | `jwt_secret_key`、`access_token_expire_minutes` と、AUTH-18 の検証 |
| `app/models/user.py`（新規） | `User` |
| `app/schemas/user.py`（新規） | `UserCreate`、`UserRead`、`normalize_email()`（§4.1 の 1〜2。登録とログインで共用） |
| `app/schemas/auth.py`（新規） | `Token` |
| `app/crud/user.py`（新規） | `get_user_by_email(db, email)`、`get_user(db, user_id)`、`create_user(db, *, email, password)`（重複時は `EmailAlreadyRegisteredError` を送出）、`authenticate_user(db, *, email, password)`（§5.2 の照合の手順。失敗の理由を区別せず `None` を返す） |
| `app/api/deps.py`（新規） | `oauth2_scheme`、`get_current_user`、`CurrentUser` |
| `app/api/routes/auth.py`（新規） | `/auth/register`、`/auth/login` |
| `app/api/routes/users.py`（新規） | `/users/me` |
| `app/api/routes/__init__.py` | 2 つのルーターを登録 |
| `alembic/versions/`（新規） | users テーブル |
| `.env.example` | §7 のキー |
| `pyproject.toml` / `uv.lock` | `pwdlib[argon2]`、`pyjwt` |
| `tests/test_auth.py`（新規） | §9 の API のテスト |
| `tests/test_security.py`（新規） | `security.py` の単体テスト（§6） |
| `tests/test_auth_config.py`（新規） | 設定値の検証（§7、T-15） |

- route に SQL を直接書かない（`crud/` を経由する）。
- `security.py` は FastAPI に依存しない（worker からも使えるようにする）。

---

## 11. 変更履歴

| 日付 | 内容 |
|---|---|
| 2026-12-08 | 初版 |
| 2026-12-08 | 実装に合わせて追記: 空の環境変数は既定値を使う（§7）、§10 に `authenticate_user`・`normalize_email`・`dummy_password_hash` とテストファイルを追加 |
| 2026-12-08 | main への名刺 CRUD のマージに合わせ、学習ドキュメントを 06-auth.md に改番。テストのロールバックは Phase 3 の `db_session` を使う |
