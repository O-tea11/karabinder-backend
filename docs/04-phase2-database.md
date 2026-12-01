# Phase 2: データベース接続とマイグレーション

PostgreSQL に接続し、`cards` テーブルを作るところまでの記録です。
**API はまだ作りません**（名刺の登録・取得は Phase 3）。

作成日: 2026-12-01 / SQLAlchemy 2.1.9 / Alembic 1.20.1 / psycopg 3.3.9

---

## 1. この Phase で作ったファイル

| ファイル | 役割 |
|---|---|
| `docker-compose.yml` | PostgreSQL（pgvector 入り）をローカルで起動する |
| `app/db/base.py` | 全モデルの親クラス `Base` と、制約の命名規則 |
| `app/db/engine.py` | 接続プールを持つ `engine` と、セッションの工場 `SessionLocal` |
| `app/db/session.py` | `get_db`（Depends で注入する DB セッション） |
| `app/models/card.py` | `Card` モデル（= `cards` テーブル） |
| `alembic.ini` / `alembic/env.py` / `alembic/script.py.mako` | マイグレーションの設定 |
| `alembic/versions/*_create_cards_table.py` | 最初のマイグレーション（自動生成） |
| `app/api/routes/health.py` | `/health/db` を追加 |

---

## 2. 全体像：4 つの登場人物

DB 周りは用語が似ていて混乱しやすいので、役割を整理します。

```
┌─────────────────────────────────────────────────────────────┐
│ engine（app/db/engine.py）                                   │
│   DB への接続をまとめて管理する人。アプリ全体で 1 つ。          │
│   接続プールを持ち、作った接続を使い回す。                      │
└───────────────────────┬─────────────────────────────────────┘
                        │ 接続を貸し出す
┌───────────────────────▼─────────────────────────────────────┐
│ Session（SessionLocal() で作る）                              │
│   1 回の処理の中で DB とやり取りする単位。リクエストごとに作る。 │
│   「まだ DB に送っていない変更」を溜めておき、commit で確定する。│
└───────────────────────┬─────────────────────────────────────┘
                        │ 操作する対象
┌───────────────────────▼─────────────────────────────────────┐
│ Base / モデル（app/db/base.py, app/models/card.py）           │
│   Python のクラスとテーブルの対応。                            │
│   Base.metadata に全テーブルの定義が集まる。                   │
└───────────────────────┬─────────────────────────────────────┘
                        │ 定義を読んで差分を計算
┌───────────────────────▼─────────────────────────────────────┐
│ Alembic（alembic/）                                          │
│   「コードの定義」と「DB の実際の状態」を比較し、              │
│   差を埋める SQL を書いたファイルを生成・適用する。            │
└─────────────────────────────────────────────────────────────┘
```

### なぜ engine と Session を分けるのか

PostgreSQL への接続は、そのたびに TCP 接続と認証が走るため 1 回あたり数ミリ秒かかります。
リクエストごとに繋ぎ直すと無駄が大きいので、**engine が接続を保持して再利用します（接続プール）**。

一方 Session は「この処理で何を読み書きしたか」を覚えておく必要があるため、
**リクエストごとに新しく作って、終わったら捨てます**。
使い回すと、前のリクエストの未確定の変更が混ざります。

---

## 3. 各ファイルの中身

### 3.1 `docker-compose.yml`

```yaml
services:
  db:
    image: pgvector/pgvector:pg17
```

#### なぜ素の `postgres` イメージではないのか

Phase 6 の「課題感での意味検索」では pgvector 拡張が必要です。
素の `postgres` イメージを使うと、拡張を自分でビルドしてインストールする手順が増えます。
`pgvector/pgvector:pg17` は**最初から pgvector が入った公式イメージ**なので、
その手間がありません（今は使いませんが、後で差し替える必要がなくなります）。

#### `volumes` に名前付き volume を使う理由

```yaml
volumes:
  - pgdata:/var/lib/postgresql/data
```

ホストのディレクトリを直接マウントすると、**Windows ではファイル権限の問題で
PostgreSQL が起動しないことがあります**。名前付き volume なら Docker が管理するので、
OS による差が出ません。`docker compose down` ではデータが残り、
`docker compose down -v` で消えます。

#### `healthcheck` を書く理由

```yaml
healthcheck:
  test: ["CMD-SHELL", "pg_isready -U karabinder -d karabinder"]
```

コンテナが起動してから PostgreSQL が接続を受け付けるまでには数秒かかります。
その間に接続しようとすると失敗するため、「準備完了かどうか」を判定する手段を用意します。
CI でも同じ仕組みを使っています（§6）。

---

### 3.2 `app/db/base.py` ─ Base と命名規則

```python
class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
```

#### `DeclarativeBase` を継承する書き方

SQLAlchemy 1.x では `Base = declarative_base()` という関数呼び出しでしたが、
2.0 からは**クラスを継承する**書き方が推奨です。
クラスなので mypy がモデルの型を正しく追跡できます。

#### 命名規則（`naming_convention`）を設定する理由

インデックスや制約に名前を付けずにテーブルを作ると、DB が自動で名前を決めます
（PostgreSQL なら `cards_company_idx` など）。
この状態でマイグレーションの巻き戻し（`downgrade`）を書くと、
**「どの名前の制約を消すのか」が環境によって変わり、失敗します**。

命名規則を固定すると、Alembic が常に同じ名前を生成します。実際に生成されたのがこれです。

```
Indexes:
    "pk_cards" PRIMARY KEY, btree (id)
    "ix_cards_company" btree (company)
    "ix_cards_industry" btree (industry)
    "ix_cards_name" btree (name)
```

`pk_cards` という名前は、`"pk": "pk_%(table_name)s"` というルールから生成されています。

#### Base を独立したファイルにする理由

`models/card.py` と `models/conversation.py` の両方が `Base` を必要とします。
もし `card.py` の中に `Base` を定義すると、`conversation.py` が `card.py` を import することになり、
テーブルが増えるほど依存が絡まります。`Base` だけを独立させれば、各モデルは `Base` のみに依存します。

---

### 3.3 `app/db/engine.py` ─ 接続の設定

```python
engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=5,
    max_overflow=10,
)
```

| 設定 | 意味 | なぜそうするか |
|---|---|---|
| `pool_pre_ping=True` | 使う前に接続が生きているか確認する | 長時間アイドルだった接続が切られていると、次のクエリでエラーになる。有効にすると自動で繋ぎ直す |
| `pool_size=5` | プールが保持する接続数 | ワーカーと API が同じ DB を使うため、合計が PostgreSQL の `max_connections`（既定 100）を超えないよう控えめにする |
| `max_overflow=10` | 一時的に増やせる上限 | アクセスが集中したときだけ接続を増やす |

```python
SessionLocal = sessionmaker(
    bind=engine,
    expire_on_commit=False,
    autoflush=False,
)
```

#### `expire_on_commit=False` が重要な理由

既定の `True` だと、**`commit()` した瞬間にオブジェクトの中身が無効化されます**。
その後 `card.id` を読もうとすると DB へ再問い合わせが走り、
セッションを閉じた後だとエラーになります。

API では「保存して、その結果を返す」処理が基本なので、`False` にしておきます。

#### `autoflush=False` にする理由

`True`（既定）だと、クエリを実行するタイミングで保留中の変更が暗黙に DB へ送られます。
便利ですが「いつ DB に書かれたのか」が追いにくくなるため、明示的に `flush` / `commit` する方針にします。

---

### 3.4 `app/db/session.py` ─ `get_db`

```python
def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

DbSession = Annotated[Session, Depends(get_db)]
```

FastAPI は **`yield` より前を「リクエスト処理の前」、後ろを「レスポンスを返した後」**に実行します。
Phase 1 の `/health` で見た依存性注入と同じ仕組みです。

#### 閉じる必要がある理由

`Session` を閉じると、使っていた接続がプールに返却されます。
閉じ忘れると接続が返ってこず、やがてプールが枯渇して**アプリ全体が止まります**（接続リーク）。
各エンドポイントで `try/finally` を書く代わりに、この 1 箇所に集約しています。

#### `commit` をここでしない理由

「どこまでを 1 つのトランザクションにするか」は処理ごとに違います。
ここで自動 `commit` すると、途中で失敗したときに**前半だけ保存された中途半端な状態**が起きえます。
`commit` は crud 層（Phase 3）で明示的に行います。

---

### 3.5 `app/models/card.py` ─ Card モデル

```python
class Card(Base):
    __tablename__ = "cards"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255), index=True)
    company: Mapped[str | None] = mapped_column(String(255), index=True)
```

#### SQLAlchemy 2.0 の書き方：型ヒントが NULL 許可を決める

| 書き方 | DB 上の定義 |
|---|---|
| `Mapped[str]` | `NOT NULL`（必須） |
| `Mapped[str \| None]` | `NULL` 許可（任意） |

1.x の `Column(String, nullable=False)` と違い、**型を書くことがそのまま定義になります**。
Pydantic と同じ考え方なので、FastAPI と組み合わせたときに頭の切り替えが要りません。

#### 氏名以外をすべて任意にした理由

OCR の結果は完全ではなく、名刺に部署や役職が書かれていない場合もあります。
必須にすると「読み取れなかったので登録できない」状態になるため、
**確実に埋まる氏名だけを必須**にし、他は後から編集できる前提にしました。

#### `index=True` を付けた列

`name` / `company` / `industry` の 3 つです。要件の「名前・会社・業界での検索」に対応します。

インデックスは検索を速くしますが、**書き込みのたびに更新されるので INSERT が遅くなり、
容量も増えます**。「検索条件に使う列だけ」に付けるのが原則です。

#### `DateTime(timezone=True)` にする理由

PostgreSQL の `timestamptz` 型になり、**UTC で保存されてタイムゾーン情報が失われません**。
`timezone=False`（既定）だと `timestamp` 型になり、「この時刻はどの地域の時刻か」が分からなくなります。

イベントの時刻が重要なアプリなので、必ず `timezone=True` を付けます。実際の動作を確認しました。

```python
c = Card(name='山田太郎', captured_at=datetime(2026,12,1,10,30,tzinfo=timezone.utc))
# 読み出すと
captured_at: 2026-12-01 10:30:00+00:00    # ← +00:00 が保持されている
```

#### `server_default=func.now()` にする理由

`created_at` の既定値を **DB 側**で入れる指定です。

```python
created_at: Mapped[datetime] = mapped_column(
    DateTime(timezone=True),
    server_default=func.now(),
)
```

Python 側で `datetime.now()` を入れると、アプリのサーバーの時計がずれている場合に不正確になります。
複数のサーバーで動かすとズレも揃いません。**DB の時計を正とする**方が安全です。

`updated_at` には `onupdate=func.now()` も付けて、UPDATE のたびに更新されるようにしています。

---

### 3.6 `app/models/__init__.py` ─ import が必要な理由

```python
from app.db.base import Base
from app.models.card import Card

__all__ = ["Base", "Card"]
```

モデルのクラスは**import された時点で `Base.metadata` に登録されます**。
import し忘れると Alembic からそのテーブルが見えず、
「テーブルを削除する」という**誤ったマイグレーションが生成されます**。

`__all__` に書いているのは、使われていないように見える import が
Lint（Ruff の F401）で消されないようにするためです。

> **Phase 3 以降の注意**: 新しいモデルを作ったら、必ずこのファイルに import を追加します。
> これを忘れたときの症状は「マイグレーションを生成したら、作ったはずのテーブルが出てこない」です。

---

### 3.7 `alembic/env.py` ─ 接続先をアプリと共有する

Alembic が `alembic init` で生成する `env.py` は、接続先を `alembic.ini` から読みます。
これを**アプリと同じ `app.core.config` から読むよう**書き換えました。

```python
settings = get_settings()
target_metadata = Base.metadata

connectable = create_engine(settings.database_url, poolclass=pool.NullPool)
```

#### `alembic.ini` に接続文字列を書かない理由

1. **パスワードがリポジトリに入ってしまう**
2. **アプリと Alembic で接続先がずれる事故**が起きうる（アプリは本番 DB、マイグレーションはローカル DB など）

`.env` を単一の情報源にすることで、両者が必ず同じ DB を指します。

#### `poolclass=pool.NullPool` にする理由

マイグレーションは 1 回実行して終わるコマンドなので、接続を使い回す必要がありません。
プールを使わない設定にすると、終了時に接続が残りません。

#### `compare_type=True` / `compare_server_default=True`

既定では**列の型の変更が検出されません**。
`String(255)` → `String(500)` のような変更を見逃さないために有効にしています。

---

### 3.8 `app/api/routes/health.py` ─ `/health/db` を追加

```python
@router.get("/health/db")
def health_check_db(db: DbSession) -> DatabaseHealthResponse:
    try:
        db.execute(text("SELECT 1"))
        revision = db.execute(text("SELECT version_num FROM alembic_version")).scalar_one_or_none()
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="database is not ready ...") from exc
    return DatabaseHealthResponse(status="ok", migration_revision=revision)
```

#### `/health` と分けた理由

`/health` はホスティング環境のヘルスチェック先として使うため、DB の状態に左右されたくありません。
DB が一時的に落ちているときにアプリのコンテナまで再起動されると、復旧が遅れます。
**「アプリが生きているか」と「DB に繋がるか」は別の関心事**として分けます。

#### 適用済みリビジョンを返す理由

`alembic_version` テーブルには、適用済みのリビジョンが 1 行だけ入っています。
これを返すことで、デプロイ後に**マイグレーションの適用漏れ**を 1 回の確認で見つけられます。
「コードは新しいのに DB が古いまま」という状態は、原因が分かりにくい障害になります。

#### 503 を返す理由

DB が落ちている状態は、コードのバグ（500）ではなく**一時的に利用できない状態**です。
503 は「あとで再試行すれば回復しうる」という意味を持つため、監視の扱いも変わります。

#### `text()` で包む理由

SQLAlchemy は生の SQL 文字列をそのまま受け付けません。`text()` で明示的に包む必要があります。
これは**意図しない SQL 文字列の組み立て（SQL インジェクション）を防ぐ**ための設計です。

---

## 4. マイグレーションの流れ

### 4.1 自動生成

```bash
uv run alembic revision --autogenerate -m "create cards table"
```

```
INFO  [alembic.autogenerate.compare.tables] Detected added table 'cards'
INFO  [alembic.autogenerate.compare.constraints] Detected added index 'ix_cards_company'
INFO  [alembic.autogenerate.compare.constraints] Detected added index 'ix_cards_industry'
INFO  [alembic.autogenerate.compare.constraints] Detected added index 'ix_cards_name'
Generating alembic/versions/20261201_0518-67995fe34f68_create_cards_table.py ... done
```

Alembic が「コードにはあるが DB には無いもの」を検出し、ファイルを生成しました。
`upgrade()` に `create_table` と `create_index`、`downgrade()` にその逆が入ります。

### 4.2 適用

```bash
uv run alembic upgrade head
```

`head` は「最新のリビジョン」を指します。未適用のものが順に適用され、
DB の `alembic_version` テーブルに適用済みリビジョンが記録されます。

### 4.3 巻き戻しの確認

マイグレーションは**戻せることまで確認**して初めて完成です。実際に試した結果です。

```bash
uv run alembic downgrade -1   # 1 つ戻す
# → cards テーブルの数: 0

uv run alembic upgrade head   # 再適用
# → cards テーブルの数: 1
```

### 4.4 `alembic check` ─ 適用漏れの検出

```bash
uv run alembic check
# → No new upgrade operations detected.
```

モデルを変更したのにマイグレーションを作っていない場合、ここで失敗します。
CI にも入れたので、**「ローカルでは動くが本番の DB には列が無い」状態がマージされるのを防げます**。

### 4.5 自動生成の限界（必ず目で確認する）

autogenerate は便利ですが、次のものは検出できない、または誤って変換されます。

| ケース | 何が起きるか |
|---|---|
| 列のリネーム | 「古い列を削除して新しい列を追加」になり、**データが消える** |
| テーブルのリネーム | 同様に削除 + 作成になる |
| インデックスの名前だけの変更 | 検出されないことがある |
| `CHECK` 制約の中身の変更 | 検出されない |

生成されたファイルは必ず読み、必要なら `op.alter_column(..., new_column_name=...)` のように書き直します。

---

## 5. 詰まった点と対処

### 5.1 自動生成されたマイグレーションが Lint に引っかかる

生成されたファイルに対して Ruff が 4 件のエラーを出しました。

```
W291 Trailing whitespace        （"Revises: " の行末）
I001 Import block is un-sorted
E501 Line too long (105 > 100)  （server_default の行）
```

これらは Alembic の生成ルールによるもので、**生成するたびに手で直すことになります**。

→ `pyproject.toml` の `[tool.ruff]` で `exclude = ["docs", "alembic/versions"]` に設定しました。
マイグレーションの**内容は人がレビューしますが、整形のルールは適用しません**。
（別プロジェクトの flake8 設定でも `--extend-exclude=migrations` としており、一般的な扱いです）

### 5.2 生成されるファイルが古い型注釈を使う

Alembic のテンプレートは `from typing import Sequence, Union` という古い書き方を生成します。
Python 3.10 以降は `str | None` と書けるため、`UP` 系のルールに引っかかります。

→ `alembic/script.py.mako`（生成テンプレート）を書き換えました。

```python
from collections.abc import Sequence
down_revision: str | Sequence[str] | None = ...
```

**テンプレートを直せば、今後生成されるファイルすべてに効きます。**
あわせて、`upgrade()` / `downgrade()` が何なのかの説明も docstring に入れました。

### 5.3 ファイル名から適用順が分からない

既定のファイル名はランダムな ID のみ（`be734ef0f745_create_cards_table.py`）で、
エディタの並び順が適用順と一致しません。

→ `alembic.ini` の `file_template` に日時を追加しました。

```
20261201_0518-67995fe34f68_create_cards_table.py
```

### 5.4 日本語版 Windows で alembic コマンドが全部失敗する（後日発覚）

Linux では問題なく動いたが、**日本語版 Windows で実行すると全コマンドが失敗した**。

```
File ".../alembic/util/compat.py", line 130, in read_config_parser
    return file_config.read(file_argument, encoding="locale")
UnicodeDecodeError: 'cp932' codec can't decode byte 0x82 in position 628:
illegal multibyte sequence
```

#### 原因

Alembic は `alembic.ini` を **`encoding="locale"`**（実行環境のロケールのエンコーディング）で読む。

| 環境 | ロケールのエンコーディング | 結果 |
|---|---|---|
| Linux / CI | UTF-8 | 日本語のコメントも読める |
| 日本語版 Windows | **cp932** | UTF-8 の日本語を読めず例外 |

`alembic.ini` に日本語のコメントを書いていたことが原因。
**CI は Linux で動くため、この不具合は CI では検出できなかった。**

#### 対処

1. `alembic.ini` を **ASCII のみ**にした（コメントを英語に書き換え）
2. 日本語の説明は `alembic/env.py`（Python のソース）と この docs に移した
3. `tests/test_config_files.py` を追加し、`.ini` ファイルに ASCII 以外の文字が
   入ったらテストが失敗するようにした

#### 他のファイルは大丈夫なのか

同じ問題が起きるのは「ロケールのエンコーディングで読まれるファイル」だけ。

| ファイル | 読み方 | 日本語を書いてよいか |
|---|---|---|
| `alembic.ini` | ロケール（cp932 になりうる） | **駄目** |
| `pyproject.toml` | TOML の仕様で UTF-8 固定 | よい |
| `.env` | `env_file_encoding="utf-8"` を明示済み | よい |
| `*.py` | Python のソースは既定で UTF-8 | よい |
| `*.mako` | Mako が既定で UTF-8 として読む | よい |
| `*.yml` | Docker Compose / GitHub Actions ともに UTF-8 | よい |

#### 学べること

**「自分の環境で動いた」は「他の環境で動く」を意味しない。**
特にエンコーディングとパス区切り文字は、Windows と Linux で挙動が変わる代表例。
CI を Linux だけで動かしている場合、Windows 固有の問題は人が踏むまで分からない。
だからこそ、**内容そのものを検査するテスト**（ロケールに依存しない形）にしておくと、
どの環境でも同じ結果が得られる。

---

## 6. CI の変更

テストが本物の PostgreSQL に接続するため、GitHub Actions に service コンテナを追加しました。

```yaml
services:
  db:
    image: pgvector/pgvector:pg17
    env:
      POSTGRES_USER: karabinder
      ...
    options: >-
      --health-cmd "pg_isready -U karabinder -d karabinder"
```

ステップも 2 つ増えています。

```yaml
- name: マイグレーションの適用（Alembic）
  run: uv run alembic upgrade head

- name: マイグレーションの適用漏れの確認
  run: uv run alembic check
```

### なぜテストで DB をモックしないのか

接続設定・ドライバ・型の扱いは「本物に繋いで初めて分かる」部分が多いためです。
モックに置き換えると、SQL の書き間違いや `timestamptz` の扱いの差異を検出できません。

---

## 7. 動作確認の結果

```bash
uv run ruff check .          # All checks passed!
uv run ruff format --check . # 23 files already formatted
uv run mypy app              # Success: no issues found in 18 source files
uv run pytest                # 4 passed
uv run alembic check         # No new upgrade operations detected.
```

PostgreSQL 16 を起動して確認した `cards` テーブルの実際の定義:

```
   Column    |           Type           | Nullable |              Default
-------------+--------------------------+----------+-----------------------------------
 id          | integer                  | not null | nextval('cards_id_seq'::regclass)
 name        | character varying(255)   | not null |
 name_kana   | character varying(255)   |          |
 company     | character varying(255)   |          |
 department  | character varying(255)   |          |
 job_title   | character varying(255)   |          |
 phone       | character varying(50)    |          |
 email       | character varying(255)   |          |
 industry    | character varying(100)   |          |
 image_url   | character varying(1024)  |          |
 captured_at | timestamp with time zone |          |
 created_at  | timestamp with time zone | not null | now()
 updated_at  | timestamp with time zone | not null | now()
Indexes:
    "pk_cards" PRIMARY KEY, btree (id)
    "ix_cards_company" btree (company)
    "ix_cards_industry" btree (industry)
    "ix_cards_name" btree (name)
```

- `timestamp with time zone`（timestamptz）になっている
- 命名規則どおり `pk_cards` / `ix_cards_*` になっている
- `created_at` の既定値が DB 側の `now()` になっている

モデル経由の読み書きも確認しました。

```
Card(id=1, name='山田太郎', company='株式会社サンプル')
created_at: 2026-12-01 05:19:50.766725+00:00
captured_at: 2026-12-01 10:30:00+00:00
```

---

## 8. この Phase で学んだこと

- **engine と Session は役割が違う**。engine は接続プールを持ちアプリに 1 つ、Session はリクエストごと。
- **`Mapped[str]` と `Mapped[str | None]` が NOT NULL を決める**。型を書くことが定義になる。
- **命名規則を固定すると downgrade が安定する**。DB が勝手に付けた名前に依存しなくなる。
- **時刻は `timezone=True` と `server_default=func.now()`**。アプリの時計ではなく DB の時計を正とする。
- **モデルは `models/__init__.py` で import する**。しないと Alembic から見えない。
- **自動生成は必ず目で確認する**。列のリネームはデータが消える操作に変換される。

---

## 次のステップ（Phase 3）

| やること | 完了条件 |
|---|---|
| `app/schemas/card.py`（`CardCreate` / `CardUpdate` / `CardRead`） | `/docs` にリクエストの入力欄が出る |
| `app/crud/card.py`（DB 操作の関数） | ワーカーからも呼べる形になっている |
| `app/api/routes/cards.py`（CRUD 5 本） | `/docs` から名刺の登録・取得・一覧・更新・削除ができる |
| テスト（テスト用 DB への差し替えを含む） | 本番の DB を汚さずに CRUD をテストできる |

ここで初めて「名刺管理アプリ」として動く状態になります。
