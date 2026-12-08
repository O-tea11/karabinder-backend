# Phase 3: 名刺の CRUD API

名刺を登録・取得・編集・削除できるようにする Phase です。
**ここから初めて「名刺管理アプリ」として動く機能**に入ります。

Issue ごとに節を追加していきます。

| Issue | 内容 | 状態 |
|---|---|---|
| #6 | 名刺を登録できるようにする（`POST /cards`） | 完了 |
| #7 | 名刺の一覧と 1 件を取得できるようにする | 未着手 |
| #8 | 名刺を編集できるようにする | 未着手 |
| #9 | 名刺を削除できるようにする | 未着手 |
| #10 | 氏名・よみ・会社名で検索できるようにする | 未着手 |

---

## Issue #6: 名刺を登録できるようにする

作成日: 2026-12-08

### 作ったファイル

| ファイル | 役割 |
|---|---|
| `app/schemas/card.py` | `CardBase` / `CardCreate` / `CardRead`（API の入出力の形） |
| `app/crud/card.py` | `create_card`（DB 操作） |
| `app/api/routes/cards.py` | `POST /cards` |
| `tests/conftest.py` | テストごとに DB を巻き戻す仕組みを追加 |
| `tests/test_cards.py` | テスト 9 本 |

### リクエストが通る道（Phase 2 の図の実装版）

```
① POST /cards  {"name": "山田太郎"}
      ▼
② app/api/routes/cards.py  create_card(payload, db)
      │   ここに来る前に ③ の検証が終わっている
      ▼
③ app/schemas/card.py  CardCreate
      │   氏名が空 / 255 文字超 / 型違い → 422 を返して終了（②は呼ばれない）
      ▼
④ app/db/session.py  get_db がセッションを作って渡す
      ▼
⑤ app/crud/card.py  create_card(db, payload)
      │   Card(**payload.model_dump()) → db.add → db.commit → db.refresh
      ▼
⑥ app/models/card.py  Card が INSERT 文に変換される
      ▼
⑦ PostgreSQL   INSERT INTO cards (...) VALUES (...) RETURNING id
      ▼
⑤→② 返ってきた Card を CardRead に変換（余計な項目を落とす）
      ▼
① 201 Created  {"name":"山田太郎", "id":1, "created_at":"...", ...}
```

### 3.1 スキーマ ─ なぜ 3 つのクラスに分けるのか

```python
class CardBase(BaseModel):     # 作成と出力で共通する項目
class CardCreate(CardBase):    # 入力（id や created_at は受け取らない）
class CardRead(CardBase):      # 出力（id・created_at・updated_at を含む）
```

入力で `id` を受け取らないのは、**採番は DB の責務**だからです。
クライアントが `id` を指定できてしまうと、既存の名刺を上書きしたり、
存在しない ID を作ったりできてしまいます。

#### 文字数の上限を DB と揃える理由

```python
name: str = Field(min_length=1, max_length=255, ...)
```

`app/models/card.py` の `String(255)` と同じ値にしています。
揃えていないと、**API の検証は通るのに INSERT で失敗**し、
クライアントには原因の分からない 500（サーバー内部のバグ）が返ります。
ここで弾けば「`name` が長すぎる」と分かる 422 を返せます。

実際のレスポンス:

```json
{"detail":[{"type":"string_too_short","loc":["body","name"],
 "msg":"String should have at least 1 character","ctx":{"min_length":1}}]}
```

`loc`（場所）・`msg`（理由）・`ctx`（条件）が自動で組み立てられます。
**この検証コードを 1 行も書いていない**点が FastAPI + Pydantic の利点です。

#### `str_strip_whitespace=True` を付けた理由

```python
model_config = ConfigDict(str_strip_whitespace=True)
```

文字列の前後の空白を自動で取り除きます。効果は 2 つです。

1. **`"   "`（空白だけ）の氏名を弾ける。** 空白を除くと空文字になり `min_length=1` で 422 になる
2. **OCR の結果を整えられる。** 読み取り結果には余分な空白が混ざりやすい

```
送信: {"name": "  山田太郎  "}  →  保存: "山田太郎"
```

#### `EmailStr` を使わなかった理由

Pydantic には `EmailStr`（メールアドレスの形式を検証する型）がありますが、使っていません。
**OCR が「@」を「a」と読み違えた場合に、登録自体ができなくなる**ためです。

このアプリの目的は「名刺と会話の記録を残すこと」なので、
入力を拒否するより、誤りを後から直せる方が利用者の負担が小さいと判断しました。

#### `examples=[...]` を書く理由

```python
name: str = Field(..., examples=["山田太郎"])
```

OpenAPI にそのまま載り、`/docs` の「Try it out」で**初期値として入ります**。
フロント担当が仕様を読むときのサンプルにもなります。

実際に生成された仕様:

```json
"name": {"type":"string","maxLength":255,"minLength":1,
         "title":"Name","description":"氏名","examples":["山田太郎"]}
```

`maxLength` / `minLength` が仕様に載るので、**フロント側も同じ制約を型として受け取れます**。

#### `from_attributes=True` が必要な場所

```python
class CardRead(CardBase):
    model_config = ConfigDict(from_attributes=True)
```

Pydantic は既定で dict からしか変換できません。これを付けると
「属性でアクセスできるオブジェクト」からも変換できるようになり、
SQLAlchemy のモデルをそのまま渡せます。

```python
CardRead.model_validate(card_orm)   # ← これができるようになる
```

（Pydantic v1 では `orm_mode = True` という名前でした）

---

### 3.2 crud 層 ─ `db.refresh` が必要な理由

```python
def create_card(db: Session, payload: CardCreate) -> Card:
    card = Card(**payload.model_dump())
    db.add(card)       # このセッションで「追加する予定」として登録（まだ SQL は飛ばない）
    db.commit()        # INSERT を実行してトランザクションを確定
    db.refresh(card)   # DB が生成した値を読み直す
    return card
```

`created_at` と `updated_at` は `server_default=func.now()` で
**DB 側が値を入れる**列なので、INSERT する前の Python 側は値を知りません。
`db.refresh` で読み直すことで、レスポンスに正しい日時を載せられます。

> `id` は INSERT 時の `RETURNING id` で取得されるため、refresh なしでも読めます。
> `refresh` を省くと `created_at` が `None` のまま返り、
> `CardRead` の検証（`created_at: datetime`）で 500 になります。

#### `payload.model_dump()` で渡せる理由

`CardCreate` の項目名を `Card` の列名と一致させてあるので、
`Card(**data)` にそのまま渡せます。一致させておくと、
**項目が増えてもこの関数を書き換えなくて済みます**。

#### `commit` を crud で行う理由

Phase 2 で `get_db` では commit しない方針にしました。
「名刺を 1 件登録する」はそれ自体で完結した操作なので、この関数の中で確定させます。
複数の操作を 1 つのトランザクションにまとめたい場合は、
commit しない関数を別に用意する方針です。

---

### 3.3 ルーター ─ 201 を返す理由

```python
@router.post("", status_code=status.HTTP_201_CREATED)
def create_card(payload: CardCreate, db: DbSession) -> CardRead:
```

200（OK）ではなく **201（Created）** は「新しいリソースを作った」という意味です。
クライアントは「作成されたのか、既にあったものが返ったのか」を
ステータスコードだけで判断できます。

`status.HTTP_201_CREATED` という定数を使っているのは、`201` という数値よりも
意図が読み取りやすく、打ち間違いにも気づきやすいためです。

#### 引数の型で取得元が決まる（Phase 1 の復習）

| 引数 | FastAPI の解釈 |
|---|---|
| `payload: CardCreate` | Pydantic のモデル → **リクエストボディ（JSON）** |
| `db: DbSession` | `Annotated[Session, Depends(get_db)]` → **依存性注入** |

`prefix="/cards"` を付けているので、関数側のパスは `""` だけです。
URL を変えるときに触るのは `APIRouter(prefix=...)` の 1 行で済みます。

---

### 3.4 テスト ─ DB を汚さない仕組み

ここが今回いちばん重要な部分です。

テストは本物の PostgreSQL に接続するため、何もしないと**テストで作ったデータが残り続けます**。

- 2 回目の実行で「名刺が 1 件あるはず」のテストが 2 件見つけて失敗する
- テストの実行順によって結果が変わる
- 開発中に自分で登録したデータが混ざる

#### 解決策：テストごとにトランザクションを巻き戻す

```python
@pytest.fixture
def db_session() -> Iterator[Session]:
    connection = engine.connect()
    transaction = connection.begin()        # ← トランザクションを開く（commit しない）
    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
    )
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()              # ← テスト中の INSERT を全部取り消す
        connection.close()
```

#### `join_transaction_mode="create_savepoint"` の意味

アプリのコード（crud 層）は内部で `db.commit()` を呼びます。
普通に `Session` を作ると、**この commit が本当に確定してしまい、外側の rollback では戻せません**。

この指定をすると、Session の commit は「**SAVEPOINT の解放**」として扱われ、
外側のトランザクションは開いたままになります。
そのため、**アプリ側のコードを変えずに**（commit を消したりせずに）後片付けができます。

> SAVEPOINT は「トランザクションの中に作る戻り先」の仕組みで、PostgreSQL が標準で持っています。

#### アプリの DB を差し替える

```python
@pytest.fixture
def client(db_session: Session) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db_session
    with TestClient(app) as test_client:
        yield test_client
```

**Phase 1 で `/health` の設定（`get_settings`）を差し替えたのと同じ仕組み**です。
依存性注入にしておく最大の利点がこれで、ここで回収できました。

`client` と `db_session` が同じトランザクションを共有するので、
**API 経由で登録した行を、テストから直接 SQL で確認できます**。

```python
def test_create_card_persists_row(client, db_session) -> None:
    response = client.post("/cards", json={"name": "鈴木一郎"})
    card = db_session.get(Card, response.json()["id"])
    assert card is not None
```

#### なぜ「レスポンスの確認」だけでは足りないのか

レスポンスの JSON だけを見ていると、**「返しているだけで保存していない」実装でもテストが通ります**。
DB を直接確認することで、INSERT と commit が行われていることまで検証できます。

#### 他の方式と比べた理由

| 方式 | 評価 |
|---|---|
| **トランザクションを巻き戻す**（採用） | ◎ マイグレーション適用後の DB をそのまま使うので本番との差が出ない。速い |
| テストごとに `create_all` / `drop_all` | △ テーブルが増えると遅い。モデル定義と Alembic が二重管理になる |
| DB をモックする | ✕ SQL の書き間違いや型の扱いの差異を検出できない |

#### 注意：ID のシーケンスは巻き戻らない

rollback で行は消えますが、**`id` の採番（シーケンス）は戻りません**。
テストを何度か実行した後に手で登録すると `id` が 44 などになります。
PostgreSQL のシーケンスはトランザクションの外で進むためで、異常ではありません。
テストで `id == 1` を期待しないよう気をつけます（上のテストは `isinstance(body["id"], int)` で確認しています）。

---

### 3.5 動作確認の結果

```bash
uv run ruff check .          # All checks passed!
uv run ruff format --check . # 28 files already formatted
uv run mypy app              # Success: no issues found in 21 source files
uv run pytest                # 14 passed
uv run alembic check         # No new upgrade operations detected.
```

サーバーを起動して確認した結果:

| 確認 | 結果 |
|---|---|
| `POST /cards {"name":"山田太郎"}` | **201** / `id`・`created_at`・`updated_at` が入り、他は `null` |
| `POST /cards {"name":""}` | **422** / `string_too_short`、`loc: ["body","name"]` |
| `POST /cards {"company":"サンプル"}` | **422** / `missing`、`loc: ["body","name"]` |
| `POST /cards {"name":"あ"×256}` | **422**（255 文字ちょうどは 201） |
| `POST /cards {"name":"  山田太郎  "}` | **201** / `"山田太郎"` として保存される |
| `/openapi.json` | `CardCreate` の `required: ["name"]`、`minLength: 1`、`maxLength: 255` が載る |

タイムゾーン付きで送った時刻が、同じ瞬間を指す値として保存されることも確認しました。

```
送信: "captured_at": "2026-12-08T10:30:00+09:00"
返却: "captured_at": "2026-12-08T01:30:00Z"
```

### 3.6 この Issue で学んだこと

- **入力の制約は DB の列定義と揃える。** ずれていると 500 になり原因が分からなくなる。
- **検証コードは書かない。** `Field(min_length=..., max_length=...)` が 422 とエラー内容を作る。
- **`server_default` の列は `db.refresh` で読み直す。** Python 側は DB が入れた値を知らない。
- **テストは本物の DB に繋ぎ、トランザクションで巻き戻す。** `join_transaction_mode="create_savepoint"` により、アプリのコードを変えずに後片付けできる。
- **保存されたことは DB を見て確認する。** レスポンスだけでは「返しているだけ」の実装を見逃す。

### 次（Issue #7）

`GET /cards`（一覧・新しい順・ページ分け）と `GET /cards/{id}`（1 件・存在しなければ 404）を実装します。
