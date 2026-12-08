# Phase 3: 名刺の CRUD API

名刺を登録・取得・編集・削除できるようにする Phase です。
**ここから初めて「名刺管理アプリ」として動く機能**に入ります。

Issue ごとに節を追加していきます。

| Issue | 内容 | 状態 |
|---|---|---|
| #6 | 名刺を登録できるようにする（`POST /cards`） | 完了 |
| #7 | 名刺の一覧と 1 件を取得できるようにする | 完了 |
| #8 | 名刺を編集できるようにする | 完了 |
| #9 | 名刺を削除できるようにする | 完了 |
| #10 | 氏名・よみ・会社名で検索できるようにする | 完了 |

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

#### 追記：巻き戻しだけでは足りなかった

Phase 3 を終えたあとに分かったことです。この巻き戻しの仕組みが保証するのは「**テストがデータを残さない**」ことだけで、「**テストを始めるときに DB が空である**」ことは保証していませんでした。

実際に起きたのは次のことです。開発中に `/docs` から名刺を 1 件登録して確認し、その行を消さずに残していたところ、`uv run pytest` が **12 件失敗**しました。

```
assert ['山田太郎', '山田太郎'] == ['山田太郎']
  Left contains one more item: '山田太郎'
```

一覧や検索の件数を確かめるテストが、手元で登録した名刺まで数えてしまったためです。**実装は正しいのにテストが落ちる**状態で、しかも「自分の環境だけ落ちる」ので原因が分かりにくくなります。

直し方は、トランザクションを開いた直後に**全テーブルの行を消してからテストに渡す**ことです。

```python
try:
    for table in reversed(Base.metadata.sorted_tables):
        session.execute(delete(table))

    yield session
finally:
    session.close()
    transaction.rollback()
    connection.close()
```

この処理を `try` の中に入れているのには理由があります。外に置くと、消す途中で失敗したときに `finally` の後片付けを通らず、**接続をプールに返さないまま例外が上がります**。接続の上限（既定で最大 15 本）を使い切った時点で、以降のテストは「接続待ち」で止まり、**本当の原因（たとえば `relation "users" does not exist`）が出なくなります**。前準備も後片付けの対象、という形にしておきます。

この `DELETE` も最後の `rollback` で元に戻るので、**手元で登録したデータは消えません**（テストから見えなくなるだけです）。消す順番を逆にしているのは、外部キーで参照されている行を先に消すと制約違反になるためです。`sorted_tables` は「参照される側が先」の順なので、逆から消せば安全です。`alembic_version` は `Base.metadata` に無いので触りません（`/health/db` のテストが読むため、消してはいけません）。

**学べること**は、「後片付け」と「前準備」は別だということです。テストを独立させるには両方必要で、片方だけだと「自分の環境では通る」状態になります。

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

## Issue #7: 名刺の一覧と 1 件を取得できるようにする

`GET /cards`（一覧・新しい順・ページ分け）と `GET /cards/{id}`（1 件・存在しなければ 404）を実装しました。

### 触ったファイル

| ファイル | 変更 |
|---|---|
| `app/crud/card.py` | `list_cards()` と `get_card()` を追加 |
| `app/api/routes/cards.py` | `GET /cards` と `GET /cards/{card_id}` を追加 |
| `app/api/routes/health.py` | `/health/db` の 503 を OpenAPI に明示（Phase 2 の持ち越し） |
| `tests/test_cards_read.py` | 新規。12 本 |
| `tests/test_cards.py` | セルフレビューで見つかった 2 点を修正 |

新しいファイルは増えていません。Phase 2 で層を分けておいたので、「crud に関数を足す → route に関数を足す」だけで済みます。

### 4.1 一覧の並び順 ─ `created_at` だけでは足りない

Issue の完了条件は「`created_at` の降順」ですが、実装では `id` も並べ替えの基準に入れています。

```python
stmt = (
    select(Card)
    .order_by(Card.created_at.desc(), Card.id.desc())
    .limit(limit)
    .offset(offset)
)
```

理由は、**`created_at` が同じ値になる名刺が普通に存在する**ことです。

`created_at` は `server_default=func.now()` で入りますが、PostgreSQL の `now()` が返すのは「**トランザクションの開始時刻**」です。文が実行された瞬間の時刻ではありません。つまり、1 つのトランザクションで 3 件登録すると、3 件の `created_at` はミリ秒まで完全に同じ値になります。

```sql
-- 同じトランザクション内なら、何度呼んでも同じ値が返る
BEGIN;
SELECT now();  -- 2026-12-08 02:19:59.019428+00
SELECT now();  -- 2026-12-08 02:19:59.019428+00
COMMIT;
```

SQL には「`ORDER BY` で同じ値だった行をどう並べるか」の規定がありません。DB はそのとき都合のよい順で返すので、**実行するたびに順番が変わりえます**。

並び順が安定しないと、ページ分けで次の事故が起きます。

```
1 ページ目（LIMIT 2 OFFSET 0）… A, B
2 ページ目（LIMIT 2 OFFSET 2）… B, C   ← B が 2 回出てくる（D が消える）
```

`LIMIT` / `OFFSET` は「並べた結果の n 件目から」という指定なので、並びが変わると境界がずれます。そこで、**必ず一意に決まる値**である `id` を 2 番目の基準に足して、並び順を一意に確定させます。この追加の基準を tie-breaker（同点の決着をつけるもの）と呼びます。

`id` は連番なので「`id` の降順」は「登録が新しい順」と一致し、`created_at` の意図とも矛盾しません。

テストでは、同じトランザクション内で 3 件登録しても `["3番目", "2番目", "1番目"]` の順で返ることを確認しています。tie-breaker を外すと、このテストは「たまたま通る」状態になります。

### 4.2 ページ分け ─ `LIMIT` / `OFFSET` を選んだ理由と限界

```python
limit: Annotated[int, Query(ge=1, le=100)] = 50
offset: Annotated[int, Query(ge=0)] = 0
```

`Query()` は「この引数はクエリパラメータ（`?limit=10&offset=0`）だ」と明示しつつ、検証条件と説明文を付けるためのものです。`ge` は greater than or equal（以上）、`le` は less than or equal（以下）の略です。

| 指定 | 意図 |
|---|---|
| `le=100` | `?limit=1000000` のようなリクエストで DB とメモリに負荷がかかるのを防ぐ |
| `ge=1` | `limit=0` は「0 件返す」= 意味のないリクエストなので弾く |
| 既定 `50` | 指定なしで全件返すと、名刺が増えるほど遅くなる |

ここでも**検証コードは書いていません**。条件を外れた値は関数に入る前に 422 で弾かれ、`loc` に `["query", "limit"]` が入ります。

#### `OFFSET` 方式の限界

`OFFSET 10000` は「**先頭から 10000 件読んで捨てる**」という動作なので、ページが深くなるほど遅くなります。件数が増えたら「前回の最後の `id` より小さいものを取る」方式（カーソル方式、keyset pagination）に変える余地があります。

```sql
-- カーソル方式のイメージ
SELECT * FROM cards WHERE id < 1234 ORDER BY id DESC LIMIT 50;
```

今回は社内向けで件数が限られる（名刺が数千件になることはまず無い）ため、実装が単純で「3 ページ目に飛ぶ」もできる `OFFSET` 方式を選びました。**必要になってから変える**判断です。

### 4.3 0 件は 404 ではない

名刺が 1 件もないときの `GET /cards` は、**200 と `[]`** を返します。404 にはしません。

「一覧」という資源（リソース）はいつでも存在していて、その中身が空であるだけです。404 は「指定した資源が存在しない」の意味なので、ここで使うと意味がずれます。

フロント側の都合でも、こちらの方が楽になります。

```ts
// 常に配列が返るなら、分岐が要らない
const cards = await getCards();
cards.map(...)          // 0 件なら何も描画されないだけ

// 404 を返す仕様だと、エラー処理の中で「これは異常ではない」と
// 判定する分岐が必要になる
```

一方 `GET /cards/{id}` は、**指定した 1 件が無いなら 404** が正しくなります。同じ「無い」でも、資源の単位が違えば答えも変わります。

### 4.4 404 を OpenAPI に載せる（Phase 2 の持ち越し）

Phase 2 で気づいた問題がここで効いてきます。FastAPI が OpenAPI に自動で載せるのは、**関数の型注釈から分かる範囲だけ**です。

```python
def get_card(card_id: int, db: DbSession) -> CardRead:
    ...
    raise HTTPException(status_code=404, ...)   # ← 型注釈に現れない
```

`raise` はシグネチャに書かれていないので、何もしないと `/docs` には 200 と 422 しか出ません。フロントは OpenAPI から型を生成するので、「404 がありうる」ことは**仕様として明示**しないと伝わりません。

```python
@router.get(
    "/{card_id}",
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "指定した id の名刺が存在しない"},
    },
)
```

同じ理由で、Phase 2 から持ち越していた `/health/db` の 503 もここで書きました。`/openapi.json` に `404` と `503` が載ることはテストで固定してあります（仕様を消してしまったら落ちる）。

### 4.5 404 を投げる場所

`crud.get_card()` は「見つからない」を `None` で返し、404 は route 層で投げます。

```python
# crud 層（HTTP を知らない）
def get_card(db: Session, card_id: int) -> Card | None:
    return db.get(Card, card_id)

# route 層（HTTP の言葉に翻訳する）
card = crud_card.get_card(db, card_id)
if card is None:
    raise HTTPException(status_code=404, detail=f"名刺が見つかりません (id={card_id})")
```

crud 層で 404 を投げてしまうと、HTTP を通らない呼び出し元（Phase 4 の OCR ワーカーなど）が困ります。ワーカーにとって「見つからない」は 404 ではなく「スキップして次へ」が正しいこともあるためです。**判断を呼び出し側に残す**ために、crud は `None` を返すだけにしています。

`db.get()` を使っているのは、主キーでの 1 件取得に特化したメソッドで、同じセッションで既に読み込んだオブジェクトがあれば SQL を発行せずに返すためです（この性質が、次の 4.6 でテストの穴になりました）。

### 4.6 セルフレビューで見つけた 2 点

PR #36 をマージする前に差分を読み直して、テストの精度に関する問題を 2 つ見つけたので、この PR で直しました。

#### (1) テストが DB のタイムゾーン設定に依存していた

```python
# 直す前
assert body["captured_at"] in ("2026-12-08T01:30:00Z", "2026-12-08T01:30:00+00:00")
```

psycopg は `timestamptz` を「**DB セッションのタイムゾーン設定**」に合わせた値で返します。Docker の PostgreSQL は UTC なので `+00:00` ですが、ローカルに直接入れた PostgreSQL が `Asia/Tokyo` 設定だと `2026-12-08T10:30:00+09:00` が返ります。**同じ瞬間なので動作は正しいのに、テストだけ落ちます**。

```python
# 直した後（表記ではなく「同じ瞬間か」で比べる）
assert datetime.fromisoformat(body["captured_at"]) == datetime.fromisoformat(
    payload["captured_at"]
)
```

#### (2) `db_session.get()` が DB を見ていなかった

「DB に行が存在すること」を確認するテストで、`db_session.get(Card, card_id)` を使っていました。しかし API 側と `db_session` は同じ Session で、`expire_on_commit=False` なので、登録された `Card` は**識別マップ**（セッション内のキャッシュ）に残っています。この状態の `get()` は **SQL を発行せず**、メモリ上のオブジェクトを返します。

つまり、「返しているだけで保存していない」実装を見逃す余地が残っていました。

```python
db_session.expire_all()   # 全オブジェクトを期限切れにする
card = db_session.get(Card, card_id)   # → 必ず DB に SELECT が飛ぶ
```

`expire_all()` は「キャッシュを捨てて、次のアクセスで読み直させる」操作です。

### 4.7 動作確認の結果

| 確認 | 結果 |
|---|---|
| `uv run ruff check .` / `format --check` | 成功 |
| `uv run mypy app` | 成功（21 ファイル） |
| `uv run pytest` | 26 件成功（Issue #6 の 14 件 + 12 件） |
| `uv run alembic check` | 新しい差分なし（DB の構造は変えていない） |

サーバーを起動して確認した結果です。

```
GET /cards                      → [(74,"三番目"), (73,"二番目"), (72,"一番目")]  新しい順
GET /cards?limit=2              → ["三番目", "二番目"]
GET /cards?limit=2&offset=2     → ["一番目"]                残り 1 件だけ返る
GET /cards?offset=100           → []                        件数を超えても 200
GET /cards?limit=101            → 422  loc: ["query","limit"]  type: less_than_equal
GET /cards/75                   → 200  id・name・created_at を含む 1 件
GET /cards/999999               → 404  {"detail":"名刺が見つかりません (id=999999)"}
GET /cards/abc                  → 422  loc: ["path","card_id"]
```

`/openapi.json` の確認結果です。

```
/cards     GET  200 → {"type":"array","items":{"$ref":".../CardRead"}}
                パラメータ limit  (default 50, maximum 100, minimum 1)
                パラメータ offset (default 0,  minimum 0)
/cards/{card_id} GET  responses: 200, 404, 422
/health/db       GET  responses: 200, 503
```

### 4.8 この Issue で学んだこと

- **`ORDER BY` には一意に決まる基準を必ず含める。** `created_at` は同じ値になりうるので、`id` を足さないとページ分けで重複・取りこぼしが出る。
- **PostgreSQL の `now()` はトランザクションの開始時刻。** 文の実行時刻ではない。
- **0 件と「1 件が無い」は別物。** 一覧は 200 と `[]`、詳細は 404。
- **`raise HTTPException` は OpenAPI に載らない。** `responses=` に書いて初めて仕様になる。
- **HTTP の判断は route 層に閉じる。** crud は `None` を返すだけにして、呼び出し側に判断を残す。
- **テストは「環境が変わっても落ちない」形で書く。** 時刻は表記ではなく瞬間で比べる。
- **ORM のキャッシュに注意する。** `get()` は SQL を発行しないことがあるので、DB を確認したいなら `expire_all()` を挟む。

## Issue #8: 名刺を編集できるようにする

`PATCH /cards/{id}` を実装し、持ち越していた `captured_at` のタイムゾーン問題も直しました。

### 触ったファイル

| ファイル | 変更 |
|---|---|
| `app/schemas/card.py` | `CardUpdate` を追加。`captured_at` を `AwareDatetime` に変更 |
| `app/crud/card.py` | `update_card()` を追加 |
| `app/api/routes/cards.py` | `PATCH /cards/{card_id}` を追加 |
| `tests/test_cards_update.py` | 新規。13 本 |
| `tests/test_cards.py` | タイムゾーンなしの値を弾くテストを追加 |

### 5.1 PUT ではなく PATCH

| メソッド | 意味 | 送らなかった項目 |
|---|---|---|
| `PUT` | 送った内容で資源を**置き換える** | 空になる（本来の挙動） |
| `PATCH` | 送った項目だけを**変える** | そのまま |

区別しているのは「**何を編集できるか**」ではなく「**送らなかった項目がどうなるか**」です。`CardUpdate` は全 10 項目が任意なので、どちらのメソッドでも編集できる項目は同じです。

たとえば「OCR が間違えた会社名と部署を直したい（残りの 8 項目は変えたくない）」場合を比べます。

| | `PATCH`（採用） | `PUT`（本来の意味） |
|---|---|---|
| 送るもの | 変えたい 2 項目だけ | 全 10 項目（変えない 8 項目も送り直す） |
| 送らなかった項目 | そのまま残る | 空になる |
| 送り忘れたとき | 何も起きない | その項目が消える |

名刺の編集で欲しいのは「**変えたい項目だけ送れば、残りはそのまま**」なので `PATCH` です。1 項目しか変えられないという意味ではなく、氏名だけ・連絡先 2 項目だけ・全項目まとめて、のように好きな組み合わせで送れます（`test_update_with_multiple_fields` で確認）。

フロント側の都合でも差が出ます。`PUT` で全項目を送り直す方式だと、2 人が同じ名刺を同時に編集したとき、後から保存した人の画面の内容で全項目が上書きされます。変更した欄だけ送れば、衝突する範囲が狭くなります。

### 5.2 PATCH の核心 ─ 「省略」と「null」を区別する

PATCH では、同じ「値が無い」ように見える 3 つを区別しなければなりません。

| リクエスト | 意味 |
|---|---|
| `{"company": "新しい会社"}` | 会社名を更新する |
| `{}` | 何も更新しない（会社名は変えない） |
| `{"company": null}` | 会社名を**消す** |

これを可能にしているのが `model_dump(exclude_unset=True)` です。

```python
for field, value in payload.model_dump(exclude_unset=True).items():
    setattr(card, field, value)
```

Pydantic は「**その項目に値が渡されたか**」を覚えています。

```python
CardUpdate(company="新しい会社").model_dump()
# → 10 項目すべて（送っていない項目も None で含まれる）

CardUpdate(company="新しい会社").model_dump(exclude_unset=True)
# → {"company": "新しい会社"}  送られた項目だけ
```

`exclude_unset=True` を忘れると、**会社名を直したいだけなのに他の 9 項目が全部空になります**。既定値の `None` と「明示的に送られた `null`」が区別できなくなるからです。テストの `test_update_only_sent_field` がこれを検出します。

#### `setattr` を使う理由

どの項目が送られてくるかは実行時にしか分からないので、`card.company = ...` のようには書けません。`setattr(card, "company", 値)`（名前を文字列で指定する代入）にしておけば、将来項目が増えてもこの関数は書き換え不要です。

#### `db.add` が要らない理由

`card` は `db.get()` で取得した「このセッションが管理しているオブジェクト」です。属性を書き換えると SQLAlchemy が変更を検知し、`commit` 時に `UPDATE` 文を自動で発行します（**変更追跡**）。新規作成の `db.add` とは違い、改めて登録する必要はありません。

何も送られなかった場合（`{}`）は変更が無いので、SQLAlchemy は `UPDATE` 文を発行しません。無意味な更新が DB に飛ばないようになっています。

### 5.3 `CardUpdate` を `CardBase` から継承しなかった理由

`CardBase` の氏名は必須（`name: str`）なので、継承すると「氏名を送らない編集」ができなくなります。編集では全項目が任意でなければならないため、別に定義しました。

項目の定義が二重になりますが、**PATCH は「省略できる」という点で作成とは性質が違う**ので、分けた方が意図が伝わります。

#### 氏名だけ `null` を拒否する

`cards` テーブルの `name` は NOT NULL です。他の項目は NULL 許可なので「`null` を送って消す」が成り立ちますが、氏名を `null` にすると `UPDATE` が失敗し、原因の分からない 500 になります。

これは**型注釈では表せません**。`name: str | None` と書くと、Pydantic は `null` を正しい値として受け付けます。「省略はできるが `null` は駄目」という条件なので、`field_validator` で明示的に弾きました。

```python
@field_validator("name")
@classmethod
def name_must_not_be_null(cls, value: str | None) -> str | None:
    if value is None:
        raise ValueError("氏名は空にできません（項目ごと省略してください）")
    return value
```

`field_validator` は `Field()` の条件（`min_length` など）では表せない検証を書く仕組みです。`HTTPException` ではなく `ValueError` を投げるのがポイントで、Pydantic が検証エラーとして集約し、FastAPI が他の 422 と同じ形の JSON に変換してくれます。

```
{"name": ""}    → 422  "String should have at least 1 character"
{"name": null}  → 422  "Value error, 氏名は空にできません（項目ごと省略してください）"
```

### 5.4 `captured_at` をタイムゾーン必須にした（方針 A）

Issue #7 から持ち越していた問題です。型を `datetime` にしていたため、オフセットのない値が通っていました。

```
"2026-12-08T10:30:00"   ← どの地域の 10:30 か決まっていない
```

この値を `timestamptz` の列に入れると、PostgreSQL は **DB セッションのタイムゾーン設定**で解釈します。設定が UTC なら 10:30 UTC（= 19:30 JST）として保存され、「10:30 JST のつもり」から 9 時間ずれます。Phase 4 で会話記録を日付で紐づけるので、ここがずれると実害が出ます。

採った方針は「**オフセットを必須にして、曖昧な値は 422 で弾く**」です。Pydantic の `AwareDatetime` 型に変えるだけで実現できます。

```python
from pydantic import AwareDatetime

captured_at: AwareDatetime | None = Field(default=None, ...)
```

```
"2026-12-08T10:30:00+09:00" → 201  （01:30Z として保存。同じ瞬間）
"2026-12-08T01:30:00Z"      → 201  （JS の toISOString() の形式）
"2026-12-08T10:30:00"       → 422  "Input should have timezone info"
```

**「サーバーが勝手に JST と解釈する」方式を選ばなかった理由**は、その前提がコードの中に隠れることです。送る側に明示させれば、ずれが起きたときに「どちらが間違えたか」がリクエストを見れば分かります。フロントは `new Date().toISOString()` が `Z` 付きを返すので、負担はありません。

#### 注意：OpenAPI では表現できない

生成される仕様は `{"type": "string", "format": "date-time"}` までで、「オフセット必須」は JSON Schema に表せません。つまりフロントの型は `string` のままで、**この制約は実行時の 422 としてしか現れません**。そのため `description` に明記し、テストで固定してあります。

### 5.5 `updated_at` の確認で分かったこと

`updated_at` は `onupdate=func.now()` を指定してあるので、`UPDATE` 文に `updated_at = now()` が自動で含まれます。route や crud で現在時刻を代入する必要はありません。

ただし、**テストの中では `created_at` と同じ値になります**。Issue #7 で扱った「PostgreSQL の `now()` はトランザクションの開始時刻を返す」という性質のためです。テストは登録と編集を同じトランザクションで行うので、両者が一致します。

```python
# これは通らない（テストの中では等しい）
assert updated_at > created_at
```

そこでテストでは、`updated_at` を**意図的に過去の値（2020-01-01）に書き換えてから編集し、それが上書きされること**を確認しています。`onupdate` を消すと過去の値が残るので、テストが落ちます。

実際のサーバーではリクエストごとにトランザクションが分かれるので、素直に後の時刻になります（手動確認）。

```
登録直後   created 2026-12-08T02:39:27.813954Z
           updated 2026-12-08T02:39:27.813954Z
PATCH 後   created 2026-12-08T02:39:27.813954Z   ← 変わらない
           updated 2026-12-08T02:39:28.860803Z   ← 1 秒後に更新された
```

「テストが通る書き方」に寄せて `>=` で妥協せず、**何を保証したいのか**（`UPDATE` 文に `updated_at` が含まれること）に合わせてテストを設計し直した、という例です。

### 5.6 存在しない id に PATCH したら 404

`PATCH /cards/999999` は 404 を返し、新規作成はしません。PATCH で作成もできる設計（upsert）にすると、**id の指定ミスで知らないうちに名刺が増えます**。編集は「既にあるものを直す」操作に限定しました。

### 5.7 動作確認の結果

| 確認 | 結果 |
|---|---|
| `uv run ruff check .` / `format --check` | 成功 |
| `uv run mypy app` | 成功（21 ファイル） |
| `uv run pytest` | 41 件成功（#6 の 16 件 + #7 の 12 件 + #8 の 13 件） |
| `uv run alembic check` | 新しい差分なし（DB の構造は変えていない） |

サーバーを起動して確認した結果です。

```
PATCH {"company":"新しい会社"}        → 200  company だけ変わり、name・job_title・captured_at は元のまま
                                            updated_at は created_at より後になる
PATCH {}                              → 200  何も変わらない（UPDATE 文が発行されない）
PATCH {"company":null}                → 200  company が null になる（name は消えない）
PATCH {"name":""}                     → 422  loc ["body","name"]  String should have at least 1 character
PATCH {"name":null}                   → 422  loc ["body","name"]  氏名は空にできません
PATCH {"captured_at":"...T10:30:00"}  → 422  loc ["body","captured_at"]  Input should have timezone info
PATCH /cards/999999                   → 404
POST  {"captured_at":"...T10:30:00"}  → 422  type: timezone_aware
```

`/openapi.json` の確認結果です。

```
/cards/{card_id} PATCH  requestBody → #/components/schemas/CardUpdate
                        responses: 200, 404, 422
CardUpdate              required なし（全項目任意）
```

### 5.8 この Issue で学んだこと

- **PATCH では「省略」と「null」を区別する。** `model_dump(exclude_unset=True)` が無いと他の項目が消える。
- **型注釈で表せない条件は `field_validator` で書く。** 「省略可だが null は不可」は型にできない。
- **`ValueError` を投げれば他の検証エラーと同じ形で 422 になる。** `HTTPException` を使う必要はない。
- **日時はタイムゾーンを必須にする。** サーバーが勝手に解釈する設計は、前提がコードに隠れる。
- **JSON Schema に表せない制約がある。** フロントには `description` とテストで伝える。
- **テストは「何を保証したいのか」から設計する。** 通る書き方に寄せて `>` を `>=` に緩めると、`onupdate` を消しても気づけない。
- **SQLAlchemy の変更追跡を使えば `db.add` は不要。** 取得したオブジェクトの属性を書き換えるだけで `UPDATE` が出る。

## Issue #9: 名刺を削除できるようにする

`DELETE /cards/{id}` を実装しました。あわせて、PR #38 のセルフレビューで挙げていた「取得と更新の間に行が消えると 500 になる」問題も直しました。

### 触ったファイル

| ファイル | 変更 |
|---|---|
| `app/crud/card.py` | `delete_card()` を追加 |
| `app/api/routes/cards.py` | `DELETE /cards/{card_id}` を追加。404 の組み立てを関数にまとめ、`StaleDataError` を 404 に変換 |
| `tests/test_cards_delete.py` | 新規。11 本 |

### 6.1 204 No Content を返す理由

削除したあとに返すものがありません。`200` で `{"deleted": true}` のような本文を返す作りもありますが、その値を見て処理を分ける必要がないので、「**成功した。本文は無い**」を 1 つで表す 204 を使います。

FastAPI では、戻り値の型を `None` にして `status_code` に 204 を指定すると、本文なしで返ります。

```python
@router.delete("/{card_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_card(card_id: int, db: DbSession) -> None:
```

本文が本当に空かは確認が必要です（`-> None` を書き忘れると `null` という 4 バイトの本文が付きます）。テストで `response.content == b""` を、手動確認で `size_download=0` を見ています。OpenAPI 側も、204 の定義に `content` が付かないことを確認しました。

### 6.2 存在しない id は 404 にした（204 にする考え方もある）

ここは**どちらでも成り立つ**ところです。

| 方式 | 根拠 |
|---|---|
| **404**（採用） | 利用者にとって「無い名刺を消そうとした」のは間違いなので、知らせる |
| 204 | 「消えている」という結果は同じ。何度呼んでも同じ結果になる（冪等）ことを重視する立場 |

社内ツールで id を手で指定する場面があるため、**打ち間違いに気づける**方を選びました。Issue の完了条件も 404 です。

2 回続けて削除すると、1 回目が 204、2 回目が 404 になります。

### 6.3 物理削除にした理由

設計ドキュメント（`docs/02-project-structure.md` §9）のとおり、行を実際に消します。`deleted_at` を立てる論理削除は、共有機能を入れるときに再検討します。

論理削除にすると、**すべての取得処理に `WHERE deleted_at IS NULL` を書く必要**があり、書き忘れた 1 か所から「消したはずの名刺」が見えてしまいます。今の規模では、消えていることが確実な物理削除の方が安全です。

テストでは DB を読み直して行が消えていることを確認しています。論理削除に変わってしまった場合もここで気づけます。

関連データについては、今は `cards` を参照するテーブルが無いので行を消すだけで済みます。会話記録（Issue #11）を追加したあとは、外部キーに `ON DELETE CASCADE` を付けるか、先に会話記録を消すかを、そのときの Issue で決めます。

### 6.4 「確認してから操作するまで」の隙間

route は「存在を確認してから操作する」という 2 段構えです。

```python
card = crud_card.get_card(db, card_id)   # ① 存在を確認
if card is None:
    raise _card_not_found(card_id)
crud_card.delete_card(db, card)          # ② 削除
```

①と②の間に、他の人が同じ名刺を削除することがあります。すると ② の文が **0 行に一致**します。このとき SQLAlchemy の反応が、UPDATE と DELETE で違います。

| 操作 | 0 行に一致したとき | このアプリの応答 |
|---|---|---|
| UPDATE（編集） | `StaleDataError` を**投げる** | 捕まえて 404 に翻訳 |
| DELETE（削除） | **警告（`SAWarning`）だけ**で処理を続ける | 204（そのまま） |

```
DELETE statement on table 'cards' expected to delete 1 row(s); 0 were matched.
```

編集で例外を捕まえているのは、放置すると **500（サーバーの不具合）** が返るためです。利用者にとっては「無い名刺を編集しようとした」だけなので、正しい答えは 404 です。

```python
try:
    updated = crud_card.update_card(db, card, payload)
except StaleDataError:
    db.rollback()
    raise _card_not_found(card_id) from None
```

`db.rollback()` を呼ぶのは、失敗した `commit` のあとセッションが使えない状態になるためです。

削除は 204 のままにしました。**利用者の目的（この名刺を消す）は結果として達成されている**ためです。誰が消したにせよ、もうその名刺は存在しません。

この編集側の対処は、PR #38 のセルフレビューで指摘として残していた点です。削除が実装されたことで到達可能になったため、ここで一緒に直しました。

#### このテストを書くときに間違えたこと

最初はこう書いていました。生の SQL で行だけを消せば、競合を再現できると考えたからです。

```python
card_id = _create(client)
db_session.execute(text("DELETE FROM cards WHERE id = :card_id"), {"card_id": card_id})

response = client.delete(f"/cards/{card_id}")
assert response.status_code == 404   # 通る。ただし理由が違った
```

**テストは通りましたが、意図した分岐を通っていませんでした。** セルフレビューで、`except` の中身を `raise AssertionError("REACHED")` に置き換えても 11 件すべて通ることを確かめて気づきました。

原因は `get_db` です。

```python
def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()        # ← ここ
```

`Session.close()` は、セッションが抱えていたオブジェクトを**すべて切り離します**。そのため次のリクエストは識別マップ（キャッシュ）が空の状態から始まり、`db.get()` は必ず DB に `SELECT` を発行します。行が無ければ素直に `None` が返るので、**存在確認の分岐で 404 になり、`StaleDataError` までは届きません**。

「利用者が編集画面を開いたまま、別の人が削除した」という状況も同じです。リクエストをまたぐと必ず `SELECT` が走るので、存在確認だけで 404 になります。つまり例外の経路に届くのは、**1 つのリクエストの中の、`SELECT` と `UPDATE` の間のごく短い時間**に限られます。

Issue #7・#8 で「`db.get()` は SQL を発行しないことがある」と学びましたが、**それはセッションが生きている間の話**でした。リクエストをまたぐと成り立ちません。

書き直したテストでは、`monkeypatch` で `get_card` の戻り値だけを「行が消えた `Card`」に差し替えています。

```python
stale_card = _stale_card(client, db_session)   # 読み込んでから行だけ消す

def fake_get_card(db: Session, card_id: int) -> Card:
    return stale_card

monkeypatch.setattr(crud_card, "get_card", fake_get_card)

response = client.patch(f"/cards/{stale_card.id}", json={"company": "新しい会社"})
assert response.status_code == 404
```

別のトランザクションを割り込ませる方法は取れません。テスト内で `INSERT` した行はまだコミットされていないので、**他の接続からは見えず、消すこともできない**からです（これは 3.4 の「テストごとに巻き戻す」仕組みの裏返しです）。そこで、route から見た状況だけを同じにしています。

削除側のテストは、実際の挙動どおり **204 を期待**する形にして、`pytest.warns(SAWarning)` で警告が出ることも押さえました。警告が出なくなったら、SQLAlchemy の挙動が変わった合図です。

もとの「生の SQL で消してから呼ぶ」テストも、**存在確認の経路**を通るテストとして残してあります。同じ 404 でも通る道が違うので、両方あって困りません。

#### ここから引き出せること

- **テストが通ったことは、意図した道を通った証拠にはならない。** 「わざと壊してみて、落ちるか」を見るのが確実な確認方法。
- **ORM の挙動は操作によって違う。** 0 行に一致したとき、UPDATE は例外、DELETE は警告。「同じようなものだから同じ反応だろう」と推測すると外す。
- **仕組みの説明を書くときは、実際に確かめる。** 最初の説明（識別マップが残るから）は、もっともらしいが間違っていた。

### 6.5 404 の組み立てを関数にまとめた

取得・編集・削除の 3 か所で同じ 404 を返すようになったので、組み立てを 1 か所にまとめました。

```python
def _card_not_found(card_id: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"名刺が見つかりません (id={card_id})",
    )
```

**`raise` ではなく `return` にした理由**があります。呼び出し側に `raise _card_not_found(id)` と書かせることで、「**この行で処理が終わる**」ことがその行から読み取れます。関数の中で `raise` してしまうと、呼び出し側は関数名を見るまで例外が飛ぶのか分かりません。

メッセージの文面がばらつくと、フロント側で「どのエンドポイントから来た 404 か」によって表示を分けたくなってしまうので、文面を揃える意味もあります。

### 6.6 認証について（今回は付けていない）

この Issue の作業中に、別のメンバーが実装した認証（Issue #16）が `main` に入りました。`app/api/deps.py` に `CurrentUser` があり、`user: CurrentUser` と引数に書くだけでログイン必須にできます。

ただし `/cards` は**今回も未保護のままにしました**。

- Issue #9 の完了条件に認証の要件が無い
- `/cards` の他のエンドポイント（登録・一覧・取得・編集）も未保護なので、削除だけ保護すると不整合になる
- 「名刺をログインユーザーごとに分ける」は **Issue #17** の範囲で、所有者の列（`owner_id`）の追加とマイグレーションを伴う

`/cards` 全体をまとめて Issue #17 で保護する、という切り分けです。

#### 他の人の変更が入ったときの手順

`main` から切ったブランチでテストが 24 件落ちました。原因は、認証で追加された `users` テーブルが手元の DB に無かったことです。

```bash
uv sync --locked          # 依存関係を lock ファイルに合わせる（認証で追加された分）
uv run alembic upgrade head   # 未適用のマイグレーションを当てる（users テーブル）
```

これで 101 件すべて通りました。**他の人の変更を取り込んだら、この 2 つを先に実行する**のが安全です。`docker compose` で DB を動かしている場合も同じです。

### 6.7 動作確認の結果

| 確認 | 結果 |
|---|---|
| `uv run ruff check .` / `format --check` | 成功 |
| `uv run mypy app` | 成功（29 ファイル） |
| `uv run pytest` | 113 件成功（認証の分を含む。今回追加は 12 件） |
| `uv run alembic check` | 新しい差分なし（DB の構造は変えていない） |

サーバーを起動して確認した結果です。

```
DELETE /cards/644        → 204  本文のサイズ 0 バイト
GET    /cards/644        → 404  {"detail":"名刺が見つかりません (id=644)"}
DELETE /cards/644（2 回目）→ 404
DELETE /cards/999999     → 404
DELETE /cards/abc        → 422
一覧                     → 削除した名刺が消え、残した名刺だけが返る
```

`/openapi.json`:

```
/cards/{card_id} DELETE  responses: 204, 404, 422
                         204 に content なし（本文を持たない）
```

### 6.8 この Issue で学んだこと

- **204 は「成功・本文なし」。** 戻り値の型を `None` にしないと `null` という本文が付く。実際に空かを確認する。
- **存在しない id への削除は 404 でも 204 でも成り立つ。** 冪等性を取るか、打ち間違いの検出を取るかの判断。
- **物理削除は「確実に消える」。** 論理削除は全ての取得処理に条件を足す必要があり、書き忘れが漏洩になる。
- **「確認してから操作する」には隙間がある。** 編集では `StaleDataError` が出るので、500 ではなく 404 に翻訳する。削除では警告だけなので 204 のままでよい。
- **テストが通っても、意図した道を通ったとは限らない。** わざと壊して落ちるかを見るのが確実。
- **`Session.close()` はオブジェクトを切り離す。** 「`db.get()` は SQL を発行しないことがある」はセッションが生きている間の話で、リクエストをまたぐと成り立たない。
- **他の人の変更を取り込んだら `uv sync --locked` と `alembic upgrade head`。** テストの大量失敗はたいていこれ。

## Issue #10: 氏名・よみ・会社名で検索できるようにする

`GET /cards?q=...` を実装しました。これで Phase 3（名刺の CRUD）は完了です。

あわせて、チームの新しい約束（`AGENTS.md`）に従って仕様書 [specs/cards.md](./specs/cards.md) を作りました。#6〜#9 で決めたことも含め、`/cards` の決まりごとを `CARD-01` のような ID 付きでまとめたものです。**この学習ドキュメントには「なぜ」を書き、仕様書には「何を」を書く**という分け方になります。

### 触ったファイル

| ファイル | 変更 |
|---|---|
| `app/crud/card.py` | `list_cards()` に `q` を追加。`_escape_like()` を追加 |
| `app/api/routes/cards.py` | `GET /cards` に `q` を追加 |
| `tests/test_cards_search.py` | 新規。17 本 |
| `docs/specs/cards.md` | 新規（仕様書） |

### 7.1 検索を別のパスにしなかった理由

`/cards/search?q=...` という作りも考えられますが、`GET /cards?q=...` にしました。

返すもの（名刺の配列）も、並び順も、ページ分けの仕組みも**一覧とまったく同じ**で、違うのは「絞り込むかどうか」だけです。パスを分けると、ページ分けや並び順を直すときに 2 か所を同じように直さなければなりません。

フロントから見ても、検索欄に文字が入ったら `?q=` を足すだけで、呼び先を切り替える必要がありません。

### 7.2 `ILIKE` ─ 部分一致（ASCII の大文字小文字を区別しない）

PostgreSQL の `ILIKE` は、`LIKE` の「英字の大文字小文字を区別しない版」です。

```sql
WHERE name ILIKE '%yamada%'   -- "Yamada Taro" にも "YAMADA" にも一致する
```

Python 側で `lower()` して比較する方法もありますが、それだと **DB から全件を取り出してから絞る**ことになります。絞り込みは DB に任せた方が、転送量も処理も少なくなります。

```python
stmt = stmt.where(
    or_(
        Card.name.ilike(pattern, escape="\\"),
        Card.name_kana.ilike(pattern, escape="\\"),
        Card.company.ilike(pattern, escape="\\"),
    )
)
```

`or_` は「3 つの項目のどれかに一致」を表します。`and_` にすると 3 つすべてに含まれる名刺しか返りません。テストでは「`山田` が 1 件目の氏名、2 件目の会社名に含まれる」状況で 2 件返ることを確認しています（`and_` だと 0 件になる）。

#### NULL の扱いを気にしなくてよい理由

`name_kana` と `company` は NULL を許す列です。NULL に対する `ILIKE` の結果は **真でも偽でもなく NULL** になります。`WHERE` が通すのは結果が真の行だけなので、その名刺は単に一致しないものとして扱われます。`IS NULL` の条件を足す必要はありません。

### 7.3 検索対象を 3 項目に絞った理由

全項目を対象にすると、絞り込みにならなくなります。たとえば「部長」で検索したとき、役職が部長の人が**全員**返ってきます。

名刺を探すときの手がかりは「名前」か「どこの会社の人か」なので、`name`・`name_kana`・`company` の 3 つにしました（仕様書 `CARD-21`）。テストでは `job_title`・`department`・`industry` が検索に引っかからないことを固定しています。

よみを対象に入れているのは、**読みは分かるが漢字が分からない相手**を探せるようにするためです。

### 7.4 `%` と `_` を打ち消す ─ 入力をパターンにしない

ここが今回いちばん注意が必要だったところです。`ILIKE` のパターンでは、記号が特別な意味を持ちます。

| 記号 | パターンとしての意味 |
|---|---|
| `%` | 任意の文字列（0 文字以上） |
| `_` | 任意の 1 文字 |

利用者の入力をそのまま埋め込むと、こうなります。

| 入力 | 起きること |
|---|---|
| `%` | `'%%%'` というパターンになり、**全件が返る** |
| `山_太郎` | `山田太郎`・`山本太郎` などに一致してしまう |

利用者は「`%` という文字を含む会社名」を探しているのであって、パターンを書いているつもりはありません。そこで、記号の前にエスケープ文字を付けて**文字そのものとして扱わせます**。

```python
def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
```

```python
Card.name.ilike(pattern, escape="\\")   # ESCAPE '\' を SQL に付ける
```

**置き換えの順番が重要**です。エスケープ文字そのもの（`\`）を最初に処理しなければなりません。逆にすると、`%` を打ち消すために足した `\` まで後の処理で二重化され、パターンが壊れます。

実際の確認結果です。

```
q=%          → ['鈴木一郎']    会社名が "100%オーガニック" の 1 件だけ（全件ではない）
q=山_太郎     → []             "山_太郎" という名刺が無いので 0 件（"山田太郎" は一致しない）
```

これは SQL インジェクションとは別の話です。値はプレースホルダ経由で渡しているので SQL の構造は壊れません。壊れるのは「検索の意味」です。**値として安全に渡すことと、その値が解釈されないことは別**という例になります。

### 7.5 空の `q` を「全件」と解釈する

`?q=` や `?q=%20%20`（空白だけ）は、絞り込まずに全件を返します。

検索欄を空にした状態は「**全件を見たい**」であって、「空文字を含む名刺を探している」ではありません。空白だけの入力も同じ扱いにしました（仕様書 `CARD-24`）。前後の空白も落としているので、入力欄からのコピー＆ペーストで空白が付いても結果が変わりません。

```python
if q is not None and q.strip():
```

`q is not None` だけでは不十分で、`q.strip()` の判定が無いと `?q=` のときに `'%%'` で検索してしまいます（結果は同じ全件ですが、無意味な `WHERE` が付きます）。

### 7.6 `ILIKE` が吸収できない揺れ ─ 全角の英字

セルフレビューで気づいた点です。`ILIKE` の「大文字小文字を区別しない」は、**ASCII の英字にしか効きません**。

```sql
SELECT lower('ＡＣＭＥ');                      -- ＡＣＭＥ（変わらない）
SELECT 'ＡＣＭＥ' ILIKE '%ａｃｍｅ%';          -- false
SELECT 'ACME'   ILIKE '%acme%';                -- true
```

`ILIKE` は内部で `lower()` を使って突き合わせますが、この DB は `--locale=C`（`docker-compose.yml` の `POSTGRES_INITDB_ARGS`）で作っているため、`lower()` が全角の英字を変換しません。

名刺には全角の英字（`ＡＢＣ商事`）が印字されていることがあるので、これは実際に当たる制限です。ひらがなとカタカナ（`やまだ` と `ヤマダ`）も別の文字として扱われます。

直すには**文字幅や字種をそろえる正規化**（NFKC）が必要で、**検索語だけ正規化しても足りません**。保存されている値も同じ形に揃えておかないと一致しないため、「保存時に正規化した列を別に持つ」といった設計が必要になります。別 Issue に回し、仕様書の 6.1 に制限として記録しました。

**「大文字小文字を区別しない」という言葉が、どの文字集合の話なのかを確かめずに書いていた**のが反省点です。仕様書の `CARD-23` も ASCII に限定する書き方に直しました。

### 7.7 速さについて ─ 今は遅くなるのを承知で選んでいる

前後に `%` が付くパターン（部分一致）では、**既存の btree インデックスは使えません**。`ix_cards_name` があっても全行を見ます。

btree は「先頭から順に並べた索引」なので、「○○で始まる」は絞れますが「○○を含む」は絞れないためです（辞書で「中間に『やま』を含む語」を引けないのと同じです）。

名刺が数千件のうちは問題になりません。遅くなってきたら `pg_trgm` 拡張と GIN インデックスを足します（別 Issue）。**今は必要のない最適化を入れず、限界を記録しておく**という判断です。

`q` に 100 文字の上限を付けたのは、この「全行を見る」性質と関係します。極端に長い検索語は絞り込みの役に立たないうえ、比較を無駄に重くします。

### 7.8 動作確認の結果

| 確認 | 結果 |
|---|---|
| `uv run ruff check .` / `format --check` | 成功 |
| `uv run mypy app` | 成功（30 ファイル） |
| `uv run pytest` | 134 件成功（今回追加は 17 件）。ストレージの 8 件は手元で実行できず（下記） |
| `uv run alembic check` | 新しい差分なし（DB の構造は変えていない） |

ストレージのテスト（`tests/test_storage.py`、Issue #18 で追加されたもの）は、RustFS を起動できない環境だったため手元では実行していません。CI にはストレージのサービスがあるので、そちらで確認されます。

サーバーを起動し、4 件の名刺（山田太郎 / 佐藤花子（会社名が山田商事）/ Yamada Taro（ACME Inc.）/ 鈴木一郎（100%オーガニック））を登録して確認しました。

```
q なし              → ['鈴木一郎', 'Yamada Taro', '佐藤花子', '山田太郎']   全件・新しい順
q=山田              → ['佐藤花子', '山田太郎']    氏名と会社名の「どちらか」で一致
q=やまだ            → ['山田太郎']                よみで一致
q=サンプル          → ['山田太郎']                会社名で一致
q=yamada / YAMADA   → ['Yamada Taro']             大文字小文字を区別しない
q=acme / ACME       → ['Yamada Taro']             会社名でも同様
q=部長              → []                          対象外の項目は検索しない
q=%                 → ['鈴木一郎']                文字として扱われる（全件にならない）
q=山_太郎           → []                          _ も文字として扱われる
q=（空）            → 全件
q=山田&limit=1      → ['佐藤花子']                ページ分けと併用できる
  同&offset=1       → ['山田太郎']
q=存在しない        → []                          404 ではなく空の配列
q が 101 文字       → 422  loc ["query","q"]  type: string_too_long
```

`/openapi.json` の `q` は、省略できる形（`anyOf` に `string`（`maxLength: 100`）と `null`）で載っています。

### 7.9 この Issue で学んだこと

- **絞り込みは DB に任せる。** Python 側で `lower()` して比較すると、全件を取り出してから絞ることになる。
- **`or_` と `and_` を間違えると静かに壊れる。** 「どれかに一致」か「すべてに一致」かは、テストで固定する。
- **NULL に対する `ILIKE` は真にならない。** `IS NULL` を足す必要はない。
- **入力をパターンに埋め込むときは、記号を打ち消す。** 値として安全に渡すこと（SQL インジェクション対策）と、その値が解釈されないことは別の問題。
- **打ち消しの置き換えは、エスケープ文字そのものを最初に処理する。** 順番を逆にするとパターンが壊れる。
- **空の入力は「条件なし」と解釈する。** 「空文字で検索」ではない。
- **部分一致は btree インデックスが効かない。** 今は承知で選び、限界をドキュメントに残しておく。
- **「大文字小文字を区別しない」は、どの文字集合の話か確かめる。** `ILIKE` が効くのは ASCII の英字だけで、全角の英字は区別される。
- **仕様書に書く前に、その文の前提を確かめる。** 返す日時についても「UTC を基準とする」と書いていたが、表記のオフセットは DB の設定で変わる（#7 でテストが落ちた理由と同じ）。

---

## Phase 3 の完了

Issue #6〜#10 がすべて終わり、名刺の CRUD と検索が揃いました。

| Issue | 内容 | エンドポイント |
|---|---|---|
| #6 | 登録 | `POST /cards` |
| #7 | 一覧・1 件取得 | `GET /cards`、`GET /cards/{id}` |
| #8 | 編集 | `PATCH /cards/{id}` |
| #9 | 削除 | `DELETE /cards/{id}` |
| #10 | 検索 | `GET /cards?q=...` |

Phase 3 を通して繰り返し出てきたのは、次の 3 つでした。

1. **検証コードは書かず、型と `Field` に任せる。** 入力の条件は宣言として書き、FastAPI が 422 を作る。
2. **DB の制約と API の制約を一致させる。** ずれると、原因の分からない 500 になる。
3. **テストは本物の DB に対して行い、トランザクションで巻き戻す。** モックだと「DB では失敗する実装」を見逃す。

そして、仕組みを説明するときは**推測せずに確かめる**こと（Issue #9 の 6.4）。もっともらしい説明が間違っていることがあります。

次は Phase 4（会話記録）です。`conversations` テーブルの追加（#11）から始まります。名刺と会話記録の関連（外部キー）を扱うため、削除時の挙動（#9 で先送りにした `ON DELETE CASCADE`）もそこで決めます。
