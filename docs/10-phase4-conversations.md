# Phase 4: 会話記録

名刺に「誰とどんな話をしたか」をひもづけて残すための実装です。Issue ごとに節を追加していきます。

| Issue | 内容 | 状態 |
|---|---|---|
| #11 | `conversations` テーブルを追加する | 完了 |
| #12 | 名刺に会話記録を追加・取得できるようにする | 完了 |
| #13 | 名刺の詳細に会話記録を含めて返す | 完了 |
| #14 | 名刺一覧に「最後に会った日」を含めて、その順に並べる | 完了 |
| #15 | 名刺にメモを追加・編集・削除できるようにする | 完了 |

仕様は [specs/conversations.md](./specs/conversations.md) と [specs/notes.md](./specs/notes.md) にあります。このドキュメントには「なぜそうしたか」を書きます。

---

## Issue #11: `conversations` テーブルを追加する

API はまだ作りません（#12）。**テーブルとモデル、名刺との関係だけ**を作る Issue です。

### 作ったファイル

| ファイル | 役割 |
|---|---|
| `app/models/conversation.py` | `Conversation` モデル（新規） |
| `app/models/card.py` | `Card.conversations` を追加 |
| `app/models/__init__.py` | `Conversation` を import |
| `alembic/versions/..._create_conversations_table.py` | マイグレーション（自動生成） |
| `tests/test_conversations_model.py` | 12 本（新規） |
| `docs/specs/conversations.md` | 仕様書（新規） |

### 1.1 「1 対多」をどう表すか

名刺 1 枚に対して、会話記録は複数あります（同じ相手に何度も会う）。関係データベースでは、これを「**多い側が、少ない側の id を持つ**」形で表します。

```
cards                conversations
+----+--------+      +----+---------+--------+
| id | name   |      | id | card_id | met_at |
+----+--------+      +----+---------+--------+
| 42 | 山田太郎|  ←── | 1  |   42    | 12/01  |
+----+--------+   └── | 2  |   42    | 12/08  |
                      +----+---------+--------+
```

逆向き（`cards` に会話記録の id を並べて持つ）にはしません。1 枚の名刺に何件ぶら下がるか決まらないので、列を何個用意しても足りなくなります。

この `card_id` のような「別の表の行を指す列」が**外部キー**で、DB は「存在しない名刺の id は入れさせない」と保証してくれます。テストでは `card_id=999999` を保存しようとして弾かれることを確かめています。アプリ側の確認を書き忘れても、**DB が最後の砦になります**。

### 1.2 `relationship` ─ Python 側で互いにたどれるようにする

外部キーがあっても、**Python のオブジェクトは互いを知りません**。`card.conversations` と書けるようにするのが `relationship` です。

```python
# Card 側
conversations: Mapped[list["Conversation"]] = relationship(back_populates="card", ...)

# Conversation 側
card: Mapped[Card] = relationship(back_populates="conversations")
```

`back_populates` は「この 2 つは同じ関係の両側だ」という宣言です。これを書くと、片方を設定したときにもう片方からも見えるようになります。書かないと、同じ関係を 2 つ別々に管理することになり、Python 上の状態が食い違います。

`Card` 側で型を文字列（`"Conversation"`）で書いているのは、**循環 import を避ける**ためです。`conversation.py` は `card.py` を import しているので、逆向きに実体で import すると輪になって壊れます。SQLAlchemy は文字列を受け取り、全モデルが読み込まれたあとに解決します。型チェック（mypy）のためには `if TYPE_CHECKING:` の中だけで import します。これは**実行時には実行されない** import で、型チェッカーだけが見ます。

### 1.3 削除の扱い ─ Issue #9 で先送りにした判断

名刺を削除したとき、その会話記録をどうするか。選択肢は 3 つありました。

| 方式 | 挙動 | 評価 |
|---|---|---|
| `ON DELETE CASCADE`（採用） | 名刺を消すと会話記録も消える | ○ 相手の分からない記録が残らない |
| `ON DELETE RESTRICT` | 会話記録があると名刺を消せない | △ 「先に全部消してください」は利用者に不親切 |
| `ON DELETE SET NULL` | 会話記録の `card_id` が空になる | ✕ 誰との会話か分からない記録が残る |

会話記録は「**その人と話した内容**」なので、相手が分からなくなった記録に価値がありません。名刺が消えるときに一緒に消えるのが自然です。認証（#17）で `cards.owner_id` が `ON DELETE CASCADE` になっているのとも揃います。

```python
card_id: Mapped[int] = mapped_column(
    ForeignKey("cards.id", ondelete="CASCADE"),
    index=True,
)
```

#### `passive_deletes=True` が必要な理由

DB 側に `ON DELETE CASCADE` を書いても、SQLAlchemy は**それを知りません**。既定では「子を全件 SELECT してから 1 行ずつ DELETE を発行する」という安全側の動きをします。会話記録が 100 件あれば 101 回の往復になります。

```python
conversations: Mapped[list["Conversation"]] = relationship(
    cascade="all, delete-orphan",
    passive_deletes=True,      # ← 削除は DB に任せる
)
```

`passive_deletes=True` は「DB が消してくれるので、こちらは何もしない」という指定です。**DB 側の設定とセットでなければなりません**。`ON DELETE CASCADE` が無いのにこれを書くと、親だけ消えて子が孤児として残ります。

`cascade="all, delete-orphan"` は別の話で、「`card.conversations` のリストから外した記録は削除する」という **Python 側の関係操作**に対する指定です。DB の `ON DELETE` とは発動する場面が違います。

#### テストを 2 本に分けた理由

削除のテストは、わざと 2 本書いています。

```python
db_session.delete(card)                                    # ORM 経由
db_session.execute(text("DELETE FROM cards WHERE ..."))    # 生の SQL
```

ORM 経由のテストだけだと、**SQLAlchemy 側の設定だけでも通ってしまいます**。マイグレーションで `ON DELETE CASCADE` を付け忘れていても気づけません。生の SQL で消すテストがあれば、DB 側の設定が本当に効いているかを確かめられます。

これが無いと、ワーカーや `psql` から名刺を消したときに「外部キー制約違反で消せない」ことに、本番で初めて気づくことになります。Issue #9 で学んだ「ORM の挙動とテストの経路」の応用です。

### 1.4 `met_at` を必須にした理由

Issue では `met_at` が必須かどうか明示されていませんでしたが、**NOT NULL** にしました。

「いつ会ったか」は会話記録の軸になる値で、Issue #14 の「最後に会った日」順の並べ替えにも使います。空を許すと、並べ替えのたびに「日時が無い記録をどこに置くか」を決めなければなりません（SQL では NULL の順序は指定しないと DB 任せになります）。

録音を始めた時刻は必ず分かるので、埋められない場面がありません。**後から緩めるのは簡単だが、後から厳しくするのは難しい**（既存データに値を入れる必要が出る。#17 の `CARD-52` がまさにそれ）ので、迷ったら厳しい側から始めます。

### 1.5 `transcript` と `summary` を `Text` にした理由

名刺の列は `String(255)` のように上限を決めていましたが、文字起こしは `Text`（上限なし）にしました。

1 時間の会話の文字起こしは数万文字になります。`String(n)` はどの数字を選んでも「超えたら保存できない」問題が残ります。**PostgreSQL では `varchar(n)` と `text` の性能差はありません**（どちらも可変長で、同じ仕組みで保存されます）。上限を決める理由が無い列は `text` にします。

逆に `event_name` は `String(255)` にしています。人が入力する短い名前で、極端に長い値は入力ミスなので、上限が制約として役に立ちます。

テストでは 10 万文字の文字起こしが切り詰められずに保存されることを確認しています。

### 1.6 `owner_id` を持たせなかった理由

#17 で `cards` に `owner_id` が付きました。会話記録にも持たせるべきか迷うところですが、**持たせません**。

会話記録は必ず名刺にひもづくので、「この会話記録は誰のものか」は**名刺をたどれば決まります**。両方に持ち主を書くと、片方だけ書き換わって食い違う余地ができます（同じ事実を 2 か所に書くと、いつかずれる）。

#12 で API を作るときは、「名刺の持ち主がログイン中のユーザーであることを確かめる」だけで足ります。仕様書 `cards.md` §10.1 にこの方針が書かれていたので、それに従いました。

将来「会話記録の一覧を名刺を経由せずに引く」場面が増えたら、`JOIN` のコストを避けるために持たせる判断もありえます。そのときは**意図して重複させる**（非正規化）という選択になります。

### 1.7 並び順をモデルに書いた

`Card.conversations` には `order_by` を指定しました。

```python
order_by="desc(Conversation.met_at), desc(Conversation.id)"
```

指定しないと並び順が DB の都合になり、実行ごとに変わりえます。**Issue #7 の「`created_at` だけでは並びが確定しない」と同じ話**で、同じ `met_at` の記録が 2 件あったときの順番を `id` で確定させています。

### 1.8 マイグレーションの確認

`uv run alembic revision --autogenerate -m "create conversations table"` で生成し、中身を目で確認しました。確認したのは次の 3 点です。

1. `ondelete='CASCADE'` が付いているか（`ForeignKeyConstraint(..., ondelete='CASCADE')`）
2. インデックスが `card_id` と `met_at` に作られているか
3. 制約の名前が命名規約どおりか（`fk_conversations_card_id_cards`、`pk_conversations`）

適用後の実物も `psql` で確認しました。

```
Indexes:
    "pk_conversations" PRIMARY KEY, btree (id)
    "ix_conversations_card_id" btree (card_id)
    "ix_conversations_met_at" btree (met_at)
Foreign-key constraints:
    "fk_conversations_card_id_cards" FOREIGN KEY (card_id) REFERENCES cards(id) ON DELETE CASCADE
```

外部キーの列に `index=True` を付けているのは、**PostgreSQL が外部キーの列に自動でインデックスを作らない**ためです（主キー側には作られます）。「この名刺の会話記録を全部出す」が主な使い方なので、毎回この列で絞り込みます。

### 1.9 セルフレビューで見つけたこと ─ テスト中の rollback が前準備を巻き戻す

このテーブルの Issue で初めて、**テストの中で `db_session.rollback()` を呼ぶテスト**を書きました（`IntegrityError` を確かめたあと、セッションを使えるようにするため）。

セルフレビューで、ここに穴があることに気づきました。PR #44 で、`conftest.py` はトランザクションを開いた直後に全テーブルを空にしてからテストに渡すようにしました。ところが `join_transaction_mode="create_savepoint"` では、`Session` の `rollback()` は **SAVEPOINT まで戻す**動きになり、**空にした `DELETE` より前に戻ってしまいます**。

実際に確かめました。手元の DB に名刺を 1 件コミットした状態で、

```
テスト開始時点の件数        → 0   （空にした状態が見えている）
db_session.rollback() のあと → 1   （開発中のデータが見えてしまう）
```

今回のテストは `rollback()` のあとに何も確かめていないので落ちませんが、**同じ書き方を真似たテストが件数を確かめると、「自分の環境だけ落ちる」状態が復活します**。PR #44 で直したはずの混ざりです。

直し方は 1 行です。空にした直後に `commit()` します。

```python
for table in reversed(Base.metadata.sorted_tables):
    session.execute(delete(table))
session.commit()      # ← SAVEPOINT の解放。空の状態が rollback で戻らなくなる
```

`create_savepoint` では `Session` の `commit()` は「SAVEPOINT の解放」なので、**外側のトランザクションは開いたまま**です。最後の `transaction.rollback()` で全部巻き戻るため、手元のデータは消えません（実行後に残っていることも確認しました）。

約束をテストの形でも残しました（`tests/test_db_isolation.py`）。DB に何も無い環境では空にする処理を消しても通ってしまうので万能ではありませんが、手元に名刺が 1 件でもあれば落ちるので、開発者の環境で気づけます。

**引き出せること**は、「後片付けの仕組みを前準備に使うと、前準備まで巻き戻る」ということです。`SAVEPOINT` のような仕組みは、どこまで戻るのかを押さえていないと、意図しない範囲を戻します。

### 1.10 動作確認の結果

| 確認 | 結果 |
|---|---|
| `uv run ruff check .` / `format --check` | 成功 |
| `uv run mypy app` | 成功（36 ファイル） |
| `uv run pytest` | 185 件成功（今回追加は 14 件） |
| `uv run alembic check` | 新しい差分なし（モデルとマイグレーションが一致） |

### 1.11 この Issue で学んだこと

- **1 対多は「多い側が id を持つ」。** 逆向きは列が足りなくなる。
- **外部キーは最後の砦。** アプリ側の確認を書き忘れても、DB が不正な id を弾く。
- **`relationship` と外部キーは別物。** 外部キーは DB の制約、`relationship` は Python 側でたどるための設定。
- **`passive_deletes=True` は DB 側の `ON DELETE CASCADE` とセット。** 片方だけだと、往復が増えるか、孤児が残る。
- **DB の設定が効いているかは、ORM を通さないテストで確かめる。** ORM 経由だけだと、SQLAlchemy の設定で通ってしまう。
- **迷ったら厳しい側（NOT NULL）から始める。** 後から緩めるのは簡単で、後から厳しくするのは既存データの移行が必要になる。
- **上限を決める理由が無い列は `text`。** PostgreSQL では `varchar(n)` と性能差が無い。
- **同じ事実を 2 か所に書かない。** 持ち主は名刺だけが持ち、会話記録はたどって決める。
- **後片付けの仕組みを前準備に使うと、前準備まで巻き戻る。** `SAVEPOINT` はどこまで戻るのかを押さえておく（1.9）。

## Issue #12: 名刺に会話記録を追加・取得できるようにする

4 本のエンドポイントを作りました。

| メソッド | パス | 役割 |
|---|---|---|
| POST | `/cards/{card_id}/conversations` | 追加 |
| GET | `/cards/{card_id}/conversations` | 一覧（新しい順） |
| PATCH | `/conversations/{conversation_id}` | 編集 |
| DELETE | `/conversations/{conversation_id}` | 削除 |

### 作ったファイル

| ファイル | 役割 |
|---|---|
| `app/schemas/conversation.py` | `ConversationCreate` / `ConversationUpdate` / `ConversationRead`（新規） |
| `app/crud/conversation.py` | DB 操作 5 つ（新規） |
| `app/api/routes/conversations.py` | 4 本のエンドポイント（新規） |
| `app/api/routes/__init__.py` | ルーターを登録 |
| `tests/test_conversations_api.py` | 29 本（新規） |

Phase 3 で作った層（schemas / crud / routes）にそのまま乗りました。**新しい考え方を足す必要がなかった**ところが、層を分けておいた効果です。

### 2.1 パスの形 ─ なぜ 2 種類に分けたのか

追加と一覧は**名刺の下**に、編集と削除は**会話記録を直接**指しています。この非対称には理由があります。

```
POST   /cards/{card_id}/conversations      追加
GET    /cards/{card_id}/conversations      一覧
PATCH  /conversations/{conversation_id}    編集
DELETE /conversations/{conversation_id}    削除
```

**追加と一覧は、どの名刺かが必ず必要**です。「会話記録を追加する」だけでは情報が足りません。だから URL に出します。`POST /conversations` に `card_id` を本文で送る形にすると、URL だけでは何に対する操作か分からず、権限の確認も本文を読むまで決まりません。

**編集と削除は、会話記録の id だけで決まります**。`id` は全体で一意なので `card_id` は要りません。それでも `/cards/{card_id}/conversations/{conversation_id}` と書く流派もありますが、こうすると **URL の 2 つの id が食い違う場合**の扱いを決めなければなりません。

```
PATCH /cards/999/conversations/5     ← 会話記録 5 は名刺 999 のものではない
                                        404 か 400 か、どちらの id を信じるか
```

決める必要のない判断を増やさないため、短い方にしました。

### 2.2 `card_id` を入力に含めない

`ConversationCreate` と `ConversationUpdate` には `card_id` がありません。どの名刺に付けるかは URL が決めるからです。

これは #17 で学んだ **Mass Assignment**（本文に書いた値がそのまま内部の項目に入ってしまう問題）の対策と同じ形です。本文で `card_id` を指定できると、**他人の名刺の id を書いて書き込めてしまいます**。

テストでは、本文に `card_id: 999999` を書いても無視され、URL の名刺に付くことを確認しています。

一方 `ConversationRead` には `card_id` を**含めます**。編集・削除が `/conversations/{id}` で行われるので、クライアントは「この記録がどの名刺のものか」を知る必要があります。**入力に含めないことと、出力に含めることは別の判断**です。

### 2.3 持ち主の確認 ─ 会話記録は `owner_id` を持たない

#11 で決めたとおり、会話記録に `owner_id` はありません。では「自分の会話記録か」をどう判断するか。**名刺をたどります**。

追加と一覧は簡単です。先に名刺を取得すれば、存在と持ち主の確認が同時に済みます。

```python
card = crud_card.get_card(db, card_id, owner_id=user.id)
if card is None:
    raise _card_not_found(card_id)
```

編集と削除は `card_id` を受け取らないので、**JOIN が必要**になります。

```python
stmt = (
    select(Conversation)
    .join(Card, Card.id == Conversation.card_id)
    .where(Conversation.id == conversation_id, Card.owner_id == owner_id)
)
```

```sql
SELECT ... FROM conversations
JOIN cards ON cards.id = conversations.card_id
WHERE conversations.id = :id AND cards.owner_id = :owner_id
```

`db.get()` を使えないのがポイントです。`db.get()` は主キーだけで引くので、**持ち主の条件を付けられません**。「取得してから持ち主を比べる」書き方になり、比較を書き忘れると他人の記録を返してしまいます。#17 の `CARD-50`（持ち主を SQL の条件に入れる）と同じ方針で、`owner_id` を**必須のキーワード引数**にしてあるので、絞り込みを忘れた呼び出しは mypy で落ちます。

他人のものは **403 ではなく 404**（存在自体を知らせない）です。名刺と文面も揃えています。

### 2.4 一覧の 0 件と、名刺が無い場合の違い

同じ `GET /cards/{card_id}/conversations` で、2 つの「無い」を区別しています。

| 状況 | 応答 |
|---|---|
| 名刺はあるが、会話記録が 0 件 | **200** と `[]` |
| 名刺そのものが無い（または他人の名刺） | **404** |

「この名刺の会話記録の一覧」という資源は、**名刺がある限り存在していて**、その中身が空であるだけです。名刺が無ければ、その一覧という資源自体がありません。Issue #7 の「0 件は 404 ではない」を一段深くした形です。

### 2.5 並び順は `met_at` ─ 登録順ではない

一覧は `met_at`（会った日時）の降順です。`created_at`（登録日時）ではありません。

**過去の会話を後から入力する**ことがあるためです。「3 日前に会った人の記録を今日入力する」場合、登録順で並べると最新として表示されてしまいます。利用者が知りたいのは「最後に会ったのはいつか」です。

```python
.order_by(Conversation.met_at.desc(), Conversation.id.desc())
```

ここでも `id` を 2 番目の基準に入れています（Issue #7 と同じ理由で、同じ `met_at` の記録が 2 件あったときの順番を確定させるため）。

テストでは、登録順と `met_at` 順が食い違う並びでデータを入れて、`met_at` 順で返ることを確かめています。

#### モデルの `relationship` を使わなかった理由

#11 で `Card.conversations` を定義しましたが、crud では使っていません。

```python
# こう書くこともできる
card = db.get(Card, card_id)
return card.conversations

# こちらにした
select(Conversation).where(Conversation.card_id == card_id)
```

`Card.conversations` は「**名刺のオブジェクトを起点にたどる**」ための定義で、使うには先に名刺を読み込む必要があります。ここでは `card_id` だけで直接引けるので、問い合わせが 1 回で済みます。`relationship` が活きるのは #13（名刺の詳細に会話記録を含めて返す）で、1 回の問い合わせで両方を取る場面です。

### 2.6 ページ分けを付けなかった

名刺の一覧には `limit` / `offset` を付けましたが、会話記録には付けていません。

**1 人の相手と会う回数は多くても数十回**で、名刺の一覧（人数が増え続ける）とは性質が違います。必要になってから足せばよく、今入れると「使われないパラメータ」を仕様とテストに抱えることになります。仕様書 `CONV-20` に「行わない」と明記して、意図的な判断であることを残しました。

### 2.7 mypy strict に怒られた ─ `dict` の不変性

404 の説明を 2 本ずつ使うので変数にまとめたところ、mypy に止められました。

```python
_CARD_NOT_FOUND = {404: {"description": "..."}}      # dict[int, dict[str, str]] と推論される
```

```
error: Argument "responses" ... has incompatible type "dict[int, dict[str, str]]";
expected "dict[int | str, dict[str, Any]] | None"
```

`dict[str, str]` は `dict[str, Any]` として渡せません。**`dict` は中身を書き換えられる**ので、もし渡せてしまうと、受け取った側が `dict[str, Any]` のつもりで数値を入れ、元の `dict[str, str]` が壊れます（これを「不変（invariant）」と言います。読み取り専用の型なら許されます）。

注釈で求められる型を宣言して解決しました。

```python
_CARD_NOT_FOUND: dict[int | str, dict[str, Any]] = {...}
```

**推論に任せると狭すぎる型になる**ことがある、という例です。

### 2.8 セルフレビューで見つけた未解決事項 ─ 一覧の応答が大きくなる

一覧は `ConversationRead` を返すので、**`transcript`（上限なしの text）が全件に入ります**。しかも `CONV-20` でページ分けを付けていません。

今は文字起こしが全部 `null` なので軽いのですが、#25（文字起こしのワーカー）が入ると変わります。実測しました。

```
5 万文字の文字起こしを持つ会話記録 20 件の一覧 → 3,034,161 バイト（約 3.0 MB）
```

これが #13（名刺の詳細に会話記録を含める）で、**いちばんよく開く画面**に乗ります。スマホの回線で 3 MB を、要約を表示するために毎回落とすことになります。文字起こしの全文は「全文を見る」を押したときにだけ必要なはずです。

直し方は 2 つあります。

| 方式 | 内容 |
|---|---|
| 一覧用の出力を分ける | 一覧は `transcript` を含まない形にし、全文は 1 件取得（`GET /conversations/{id}`）で返す |
| ページ分けを入れる | `limit` / `offset` を足す。ただし 1 件が大きいままなので、根本の解決にはならない |

**今回は直していません。** 一覧の形を変えるのはフロントの型に影響する判断で、Issue #12 の範囲を超えます。ただし**フロントが型を生成したあとに変えると破壊的変更になる**ので、#13 で会話記録を名刺の詳細に含めるときに必ず決めるべき事項として、仕様書 `CONV-20` に注記として残しました。

**引き出せること**は、「上限のない列を一覧に載せると、一覧の応答に上限が無くなる」ということです。#11 で `transcript` を `text` にした判断（上限を決める理由が無い）は正しいのですが、**その列をどこで返すかは別の判断**でした。

### 2.9 動作確認の結果

| 確認 | 結果 |
|---|---|
| `uv run ruff check .` / `format --check` | 成功 |
| `uv run mypy app` | 成功（39 ファイル） |
| `uv run pytest` | 214 件成功（今回追加は 29 件） |
| `uv run alembic check` | 新しい差分なし（DB の構造は変えていない） |

サーバーを起動し、ユーザー 2 人・名刺 1 枚で確認した結果です。

```
POST 会話記録（met_at だけ）        → 201  id・card_id が付き、他は null
GET  一覧（met_at がばらばらの 4 件） → 12/15, (日時のみ), 12/08, 12/01 の順（met_at の降順）
PATCH summary だけ                   → 200  event_name は元のまま
PATCH {}（空）                       → 200  何も変わらない
PATCH met_at=null                    → 422  loc ["body","met_at"]  会った日時は空にできません
POST タイムゾーンなしの met_at       → 422  type: timezone_aware
POST 存在しない名刺                  → 404  名刺が見つかりません (id=999999)
他人が PATCH                         → 404  会話記録が見つかりません (id=191)
他人が GET 一覧                      → 404  名刺が見つかりません (id=3563)
未ログインで GET 一覧                → 401  Not authenticated
DELETE 会話記録                      → 204（本文なし）
DELETE 2 回目                        → 404
名刺は残っている                     → 200
名刺を削除 → 会話記録も消えている    → 404（#11 の ON DELETE CASCADE が API 経由でも効く）
```

### 2.10 この Issue で学んだこと

- **URL の形は「何が必ず必要か」で決める。** 追加には名刺が必要、編集には不要。非対称でよい。
- **id を 2 つ並べると、食い違う場合の判断が増える。** 決める必要のない判断は作らない。
- **入力に含めないことと、出力に含めることは別。** `card_id` は入力では危険（Mass Assignment）、出力では必要。
- **持ち主を持たない資源は、親をたどって JOIN で絞る。** `db.get()` では条件を付けられない。
- **「0 件」と「親が無い」は別の応答。** 一覧は 200 と `[]`、親が無ければ 404。
- **並び順は利用者が知りたい順。** 登録順ではなく、会った日時。
- **今要らないものは入れない。** ページ分けは必要になってから。仕様書に「行わない」と書き残す。
- **mypy の推論は狭いことがある。** `dict` は不変なので、求められる型を注釈で宣言する。
- **上限のない列を一覧に載せると、一覧の応答に上限が無くなる。** 列の型の判断と、どこで返すかの判断は別（2.8）。

## Issue #13: 名刺の詳細に会話記録を含めて返す

`GET /cards/{id}` の応答に会話記録を含めました。あわせて、#12 のセルフレビューで未解決にしていた「一覧の応答が 3 MB になる」問題も解決しています。

### 触ったファイル

| ファイル | 変更 |
|---|---|
| `app/schemas/conversation.py` | `ConversationSummaryRead`（文字起こしなし）を追加し、`ConversationRead` がそれを継承する形にした |
| `app/schemas/card.py` | `CardDetailRead`（`CardRead` + `conversations`）を追加 |
| `app/crud/card.py` | 詳細用の取得関数を追加（`selectinload`）。#15 でメモも読むようになり `get_card_detail()` に改名した |
| `app/api/routes/cards.py` | `GET /cards/{id}` が `CardDetailRead` を返すようにした |
| `app/api/routes/conversations.py` | 一覧を軽い形に変え、`GET /conversations/{id}` を追加 |
| `tests/test_card_detail.py` | 新規。10 本 |
| `tests/test_conversations_api.py` | 出力の形の変更に合わせて修正し、1 件取得のテストを追加 |

### 3.1 出力を 2 つの形に分けた

#12 のセルフレビューで見つけた「一覧が文字起こしを全件含む」問題への対応です。実測で **5 万文字 × 20 件 = 約 3.0 MB** でした。

```
ConversationSummaryRead   文字起こしなし   一覧、名刺の詳細
ConversationRead          文字起こしあり   1 件取得、追加、編集
```

継承の向きが要点です。**軽い形を基本にして、全文つきがそれを継承**します。

```python
class ConversationSummaryRead(BaseModel):
    ...                      # transcript 以外の全項目

class ConversationRead(ConversationSummaryRead):
    transcript: str | None   # 1 項目足す
```

逆向き（全部入りから 1 項目減らす）はできません。Pydantic や dataclass の継承は**項目を足す方向にしか働かない**ので、「減らした形」が必要なら、少ない方を親にします。

全文を見るための `GET /conversations/{id}` を足しました。これで「一覧は軽く、全文は押したときだけ」という形になります。

### 3.2 一覧と詳細で形を分ける

`GET /cards`（一覧）と `GET /cards/{id}`（詳細）で返す形を分けました。

| エンドポイント | 形 | 会話記録 |
|---|---|---|
| `GET /cards` | `CardRead` | 含まない |
| `GET /cards/{id}` | `CardDetailRead` | 含む（文字起こしなし） |

一覧に会話記録を含めると、**名刺 1 件につき会話記録の配列が付きます**。50 人の名刺を一覧すれば 50 人分の会話記録が応答に入ります。一覧で知りたいのは「誰がいるか」で、話した内容は詳細を開いてからです。

`CardDetailRead` が `CardRead` を継承しているので、名刺側の項目が増えたときに両方に書く必要はありません。

会話記録が 0 件のときは、**項目を省略せず空の配列**を返します（`CARD-57`）。項目が無いときと空のときで形が変わると、フロントが「`conversations` が無い場合」の分岐を書かなければなりません。

セルフレビューで、この決まりが**型の上では守られていない**ことに気づきました。最初は `default_factory=list` を付けていたのですが、既定値のある項目を Pydantic は「省略できる」と判断し、**OpenAPI の `required` から外れます**。

```
required: ['name', 'id', 'created_at', 'updated_at', 'image_url']   ← conversations が無い
```

サーバーは必ず配列を返すのに、生成される型は `conversations?: ConversationSummaryRead[]` になり、フロントは `card.conversations?.map(...)` と書く必要が出てきます。**分岐を書かせないための決まりが、分岐を生む**ことになっていました。

既定値を外して `required` に入るようにしました。この形を組み立てるのは route だけで、`selectinload` で読み込み済みの `Card` から変換するため、値が欠けることはありません。

```
required: ['name', 'id', 'created_at', 'updated_at', 'conversations', 'image_url']
```

**引き出せること**は、「サーバーの挙動が正しくても、型に出ていなければ利用者には守られていないのと同じ」ということです。

### 3.3 `selectinload` ─ N+1 問題

何も指定しないと、`card.conversations` に触れた瞬間に SQLAlchemy が別の `SELECT` を発行します（**遅延読み込み**）。

```python
stmt = select(Card).options(selectinload(Card.conversations)).where(...)
```

`selectinload` を付けると、名刺を取ったあとに「その名刺に属する会話記録」をまとめて 1 回で取ります。

```sql
SELECT * FROM cards WHERE id = :id AND owner_id = :owner_id
SELECT * FROM conversations WHERE card_id IN (:id) ORDER BY met_at DESC, id DESC
```

#### `joinedload` を選ばなかった理由

`joinedload` は `JOIN` で 1 回にまとめる方式です。1 対多では**名刺の列が会話記録の件数ぶん繰り返されて**返ります（名刺 1 件 × 会話記録 100 件 = 100 行、名刺の内容が 100 回）。件数が増えるほど無駄が増えるので、**件数が読めない 1 対多では `selectinload`**、1 対 1 や多対 1（名刺 → 持ち主など）では `joinedload` が向きます。

#### `get_card` と分けた理由

編集・削除は会話記録を使わないので、読み込む必要がありません。常に読み込む作りにすると、使わない問い合わせが毎回 1 回増えます。

### 3.4 N+1 のテストが「通ってしまった」話

ここが今回いちばんの学びでした。Issue の完了条件は次のとおりです。

> `selectinload` で読み込み、会話の件数が増えても発行される SQL の数が増えない（N+1 にならない）ことをテストで確認する。

そこで、SQLAlchemy の `before_cursor_execute` イベントで `SELECT` を数え、「会話記録 1 件のとき」と「10 件のとき」で数が同じことを確かめるテストを書きました。通りました。

**念のため `selectinload` を外して実行したら、やはり通りました。**

理由を考えると当然でした。**1 枚の名刺では、遅延読み込みでも会話記録の `SELECT` は 1 回だけ**です。件数ぶん走るのは「複数の名刺について会話記録を読む」場合です。つまり、

```
名刺 1 枚 + selectinload … SELECT 2 回
名刺 1 枚 + 遅延読み込み … SELECT 2 回（タイミングが違うだけ）
```

完了条件の文面は満たしているのに、**`selectinload` が効いているかは何も確かめていませんでした**。

#### 書き直したテスト

crud から返ってきたオブジェクトに触れたときに、**SQL が 1 本も出ないこと**を確かめる形にしました。

```python
card = crud_card.get_card_detail(db_session, card_id, owner_id=...)

with count_selects() as statements:
    loaded = list(card.conversations)

assert statements == []      # selectinload を外すとここで SELECT が走る
```

`selectinload` を外して実行し、**今度は落ちること**を確認しました。

```
AssertionError: 会話記録に触れたときに SELECT が走った:
['SELECT conversations.id, ... FROM conversations WHERE %(param_1)s::INTEGER = conversations.card_id ...']
```

件数を比べるテストも、限界を docstring に書いたうえで残しています（完了条件そのものの確認になるため）。

#### これが効いていないと何が起きるか

1 枚なら動きますが、**「複数の名刺について会話記録を読む」処理を書いた瞬間に N+1 になります**（#14 の「最後に会った日」順がまさにそれです）。また、セッションを閉じたあとに触ると `DetachedInstanceError` で失敗します。

**引き出せること**は、「完了条件の文面を満たすテストと、意図を守るテストは別」ということです。Issue #9 で「わざと壊して落ちるか見る」を学びましたが、今回はそれを実際にやって助かりました。

### 3.5 動作確認の結果

| 確認 | 結果 |
|---|---|
| `uv run ruff check .` / `format --check` | 成功 |
| `uv run mypy app` | 成功（40 ファイル） |
| `uv run pytest` | 229 件成功（今回追加は 15 件） |
| `uv run alembic check` | 新しい差分なし（DB の構造は変えていない） |

サーバーを起動し、会話記録 3 件（met_at がばらばら）の名刺で確認しました。

```
GET /cards/{id}        → conversations: 3 件、並びは 12/15, 12/08, 12/01（met_at の降順）
                          項目: audio_url, card_id, created_at, event_name, id,
                                met_at, summary, updated_at
                          transcript を含む: False
GET /cards             → conversations を含む: False
GET /conversations/{id} → transcript: "全文 2026-12-15 を …"（全文が返る）
会話記録 0 件の名刺     → conversations: []
GET /conversations/999999 → 404 ／ 未ログイン → 401
```

### 3.6 この Issue で学んだこと

- **「減らした形」が必要なら、少ない方を親にする。** 継承は項目を足す方向にしか働かない。
- **一覧と詳細で返す形を分ける。** 一覧で知りたいのは「誰がいるか」だけ。
- **0 件は項目を省略せず空の配列。** 形が変わるとフロントに分岐が増える。既定値を付けると OpenAPI の `required` から外れ、型の上では「省略できる」ことになってしまう。
- **1 対多は `selectinload`、1 対 1 や多対 1 は `joinedload`。** `JOIN` は親の列を子の件数ぶん繰り返す。
- **必要なときだけ読み込む。** 編集・削除は会話記録を使わないので、取得を分ける。
- **完了条件を満たすテストと、意図を守るテストは別。** 件数を比べるだけでは `selectinload` の有無が分からなかった。
- **わざと壊して落ちるか見る。** 今回はそれで、テストが何も守っていないことに気づけた。

## Issue #14: 名刺一覧に「最後に会った日」を含めて、その順に並べる

フロントの名刺一覧は「最後に会った日」の順で表示しています。それを API から返せるようにしました。**#13 で予告した「本物の N+1」が現れる回**です。

### 触ったファイル

| ファイル | 変更 |
|---|---|
| `app/models/card.py` | `last_met_at` を `query_expression()` で宣言 |
| `app/crud/card.py` | `_last_met_at_expression()` を追加し、取得の 3 関数に `with_expression` を付けた。並び順を変更 |
| `app/schemas/card.py` | `CardRead` に `last_met_at` を追加 |
| `tests/test_cards_last_met.py` | 新規。12 本 |
| `tests/test_card_detail.py` | SQL の数え方を直した（下記 4.5） |

### 4.1 集計を DB に任せる ─ 相関副問い合わせ

「最後に会った日」は、その名刺の会話記録の `met_at` の最大値です。Python で書くなら `max(c.met_at for c in card.conversations)` ですが、**それをやると名刺の件数ぶん問い合わせが増えます**（50 件の一覧で 51 回）。これが本物の N+1 です。

集計は DB に計算させます。

```python
select(func.max(Conversation.met_at))
    .where(Conversation.card_id == Card.id)   # 外側の Card を参照する
    .scalar_subquery()
```

```sql
SELECT cards.*, (SELECT max(conversations.met_at)
                 FROM conversations
                 WHERE conversations.card_id = cards.id) AS last_met_at
FROM cards WHERE cards.owner_id = :owner_id
ORDER BY last_met_at DESC NULLS LAST, cards.created_at DESC, cards.id DESC
LIMIT 50
```

`scalar_subquery()` は「1 行 1 列だけを返す問い合わせ」を**列と同じように使える形**にするものです。外側の `cards.id` を参照しているので名刺ごとに評価されます（**相関副問い合わせ**）。名刺が 1 件でも 100 件でも、発行される SQL は **1 本**です。

`GROUP BY` で書く方法（`LEFT JOIN conversations` して `GROUP BY cards.*`）もありますが、名刺の全列を `GROUP BY` に並べる必要があり、列が増えるたびに書き換えることになります。相関副問い合わせの方が、やりたいこと（名刺ごとに 1 つの値を求める）がそのまま読めます。

#### 「SQL は 1 本」は「費用が一定」ではない

セルフレビューで、この説明が足りないことに気づきました。発行される SQL が 1 本であることと、仕事量が増えないことは別です。実際の実行計画を見ました（名刺 200 件・`LIMIT 50`）。

```
Limit (actual rows=50 loops=1)
  ->  Sort
        Sort Key: ((SubPlan 1)) DESC NULLS LAST, cards.created_at DESC, cards.id DESC
        ->  Seq Scan on cards  (actual rows=200 loops=1)
              Filter: (owner_id = ...)
              SubPlan 1
                ->  Aggregate (actual rows=1 loops=200)   ← 200 回
```

`loops=200` が答えです。**並べ替えの基準に使っているので、ページに載る 50 件だけでなく、その人の名刺すべてについて評価されます**。並べてからでないと「上位 50 件」が決まらないためで、これは `ORDER BY` に計算値を使う限り避けられません。名刺が数千件になって遅くなったら、そのとき「列に保存しておく」方式に切り替えます。

もう 1 つ、この計画で分かった良い知らせがあります。SQL の文面では副問い合わせが 2 回（`SELECT` の並びと `ORDER BY`）現れますが、**計画には `SubPlan 1` が 1 つだけ**です。PostgreSQL が同じものと認識して 1 回分にまとめています。「2 回書いてあるから 2 倍かかる」ことはないので、わざわざ書き方を変える必要はありません（後から読む人が「直した方がいい」と思わないよう、ここに残しておきます）。

### 4.2 `query_expression` ─ 「列ではない項目」をモデルに置く

最初は「名刺と集計値の組」を crud から返す形にしました。

```python
class CardWithLastMet(NamedTuple):
    card: Card
    last_met_at: datetime | None
```

これだと route 側で詰め替えが必要になります。

```python
CardRead.model_validate(row.card).model_copy(update={"last_met_at": row.last_met_at})
```

**これは動きませんでした。** `last_met_at` を必須の項目にしたので、`model_validate(card)` の時点で「項目が無い」と検証に失敗します。`model_copy` は検証の**あと**なので間に合いません。

```
ValidationError: 1 validation error for CardRead
  Field required [type=missing, input_value=Card(id=6323, name='山田太郎', ...)]
```

書き直したのが SQLAlchemy の `query_expression` です。

```python
# モデル（列は作られない）
last_met_at: Mapped[datetime | None] = query_expression()

# crud（値を入れる）
select(Card).options(with_expression(Card.last_met_at, _last_met_at_expression()))
```

これで `Card.last_met_at` が**普通の属性として読める**ようになり、route は `CardRead.model_validate(card)` のままで済みます。テーブルに列は作られないので、マイグレーションも要りません（`alembic check` で差分なしを確認）。

#### 列にしなかった理由

`cards` に `last_met_at` 列を持たせて、会話記録を足すたびに更新する方法もあります。読むのは速くなりますが、**同じ事実が 2 か所に存在します**。会話記録を削除したときに更新を忘れれば、そのまま食い違います。#11 で「会話記録に `owner_id` を持たせない」と判断したのと同じ考え方で、**計算できるものは計算する**を選びました。

件数が増えて遅くなったら、そのとき初めて「保存しておく」方式を検討します。

#### `query_expression` の注意点

`with_expression` を付けずに取得すると、`last_met_at` は黙って `None` になります。つまり**付け忘れると「会ったことがない」と嘘をつきます**。

そこで、名刺を返すすべての取得関数（`list_cards`・`get_card`・`get_card_detail`）に付け、モデルのコメントにもそのことを書きました。取得の入口が crud の 3 関数に限られているので、この約束は守りやすい形になっています。

### 4.3 `NULLS LAST` ─ PostgreSQL は降順で NULL を先に置く

会話記録が 1 件も無い名刺の `last_met_at` は `NULL` です。ここで PostgreSQL の挙動を知っておく必要があります。

```
ORDER BY last_met_at DESC            → NULL が先頭（NULLS FIRST が既定）
ORDER BY last_met_at DESC NULLS LAST → NULL が最後
```

指定しないと、**まだ会話記録を入れていない名刺が一覧の先頭に並びます**。「最後に会った日の順」として意味をなしません。

```python
last_met_at.desc().nullslast()
```

並び順は 4 段です。

| 順 | 基準 | 役割 |
|---|---|---|
| 1 | `last_met_at` の降順 | 最近会った人を上に |
| 2 | `NULLS LAST` | 会話記録が無い名刺を後ろに |
| 3 | `created_at` の降順 | 同じ日に会った名刺・会話記録が無い名刺の中での順番 |
| 4 | `id` の降順 | それでも同値のときの決着（Issue #7 と同じ） |

### 4.4 `last_met_at` を `CardRead` に入れた影響

`CardRead` に必須の項目を足したので、**同じ形を返すすべてのエンドポイント**（登録・一覧・取得・編集・画像）が値を返す必要が出ました。最初に実装したときは 55 件のテストが落ちました。

対応として、取得の 3 関数すべてに `with_expression` を付けました。これで追加の問い合わせはゼロです。

- 一覧・詳細 … 元々の SELECT に副問い合わせが乗る
- 編集・画像 … 持ち主の確認で呼ぶ `get_card` に乗る
- 登録 … 直後なので値は常に `null`（`get_card` を通らないが、INSERT 後のオブジェクトでは `None`）

**一覧と詳細で項目を揃えた**のは、フロントが同じ「名刺」の型を使えるようにするためです（`CARD-61`）。片方に無いと、編集の応答を一覧の状態に反映するときに型が合いません。

### 4.5 #13 のテストを直した

`selectinload` の確認で「`conversations` という語を含む SELECT が 1 本」を数えていたテストが落ちました。

名刺を取る SELECT 自体が `conversations` への副問い合わせを含むようになったためです（語で数えると 2 本になる）。数えたいのは「**会話記録の行を読み込む SELECT**」なので、`SELECT conversations.` で始まる文に絞りました。

**テストが実装の都合に依存していた**例です。文字列で SQL を見るテストは、こういう形で壊れます。壊れたときに「何を数えたかったのか」に戻れるよう、理由をコメントに残しました。

### 4.6 N+1 のテストを、今度は本当に確かめた

#13 では、テストが `selectinload` の有無を検出できていませんでした。今回は**素朴な実装に差し替えて落ちるか**を先に確かめました。

差し替えた実装（名刺ごとに集計の問い合わせを発行する形）:

```python
cards = list(db.scalars(stmt).all())
for card in cards:
    card.last_met_at = db.scalar(
        select(func.max(Conversation.met_at)).where(Conversation.card_id == card.id)
    )
```

結果は期待どおりでした。

```
AssertionError: 名刺の件数で SELECT の数が変わっている（1 件: 3、10 件: 12）。
```

名刺 10 件で 9 本増えています。これが N+1 です。#13 のテストと違って、**今回は「名刺の件数」を変えている**ので、件数ぶん増える実装なら必ず落ちます。

### 4.7 動作確認の結果

| 確認 | 結果 |
|---|---|
| `uv run ruff check .` / `format --check` | 成功 |
| `uv run mypy app` | 成功（40 ファイル） |
| `uv run pytest` | 241 件成功（今回追加は 12 件） |
| `uv run alembic check` | 新しい差分なし（列を作っていないため） |

サーバーを起動し、「1 か月前に会った人」「昨日会った人」「会話記録なし」の 3 枚で確認しました。

```
GET /cards?limit=2           → ['昨日会った人', '1か月前に会った人']
GET /cards?limit=2&offset=2  → ['会話記録なし']        会話記録が無い名刺は後ろ
GET /cards/{id}（詳細）      → last_met_at: 2026-12-09T01:00:00Z / conversations: 2 件
POST /cards（登録直後）      → last_met_at: null
PATCH /cards/{id}            → last_met_at: 2026-12-09T01:00:00Z
GET /cards?q=会った          → [('昨日会った人', '2026-12-09T01:00:00Z'),
                                 ('1か月前に会った人', '2026-11-10T01:00:00Z')]
```

### 4.8 この Issue で学んだこと

- **集計は DB に任せる。** Python 側で `max` を取ると、名刺の件数ぶん問い合わせが増える（本物の N+1）。
- **相関副問い合わせは「名刺ごとに 1 つの値」を 1 本の SQL で求められる。** `GROUP BY` だと名刺の全列を並べることになる。
- **「SQL は 1 本」と「費用が一定」は別。** 並べ替えに使う計算値は、ページに載らない行も含めて全件で評価される（実行計画の `loops` で確かめられる）。
- **`query_expression` は「列ではないがモデルで読みたい項目」に使える。** マイグレーションは要らないが、`with_expression` の付け忘れが静かな嘘になる。
- **計算できるものは列にしない。** 保存すると同じ事実が 2 か所になり、更新を忘れたときに食い違う。
- **PostgreSQL は降順で NULL を先に置く。** `NULLS LAST` を書かないと、会ったことのない人が先頭に並ぶ。
- **`model_copy(update=...)` は検証のあと。** 必須の項目を後から足すことはできない。
- **SQL を文字列で見るテストは、実装の都合で壊れる。** 何を数えたかったのかをコメントに残しておく。
- **素朴な実装に差し替えて、テストが落ちるかを先に確かめる。** #13 の反省をそのまま実行した。

## Issue #15: 名刺にメモを追加・編集・削除できるようにする

録音とは別に、気づいたことを手で書いて残せるようにしました。Phase 4 の最後の Issue です。

### 作ったファイル

| ファイル | 役割 |
|---|---|
| `app/models/note.py` | `Note` モデル（新規） |
| `alembic/versions/..._create_notes_table.py` | マイグレーション（自動生成） |
| `app/schemas/note.py` | `NoteCreate` / `NoteUpdate` / `NoteRead`（新規） |
| `app/crud/note.py` | DB 操作 4 つ（新規） |
| `app/api/routes/notes.py` | 3 本のエンドポイント（新規） |
| `app/schemas/card.py` | `CardDetailRead` に `notes` を追加 |
| `app/crud/card.py` | 詳細の取得でメモも読み込み、`get_card_detail()` に改名 |
| `tests/test_notes_api.py` | 新規。28 本 |
| `tests/test_card_detail.py` | メモの読み込みのテストを追加（2 本） |
| `docs/specs/notes.md` | 仕様書（新規） |

**会話記録（#11・#12）の形をほぼそのまま写しました。** 判断がすでに済んでいる部分（パスの形、持ち主の確認、404 の方針、`StaleDataError` の扱い）は同じにし、違う部分だけを考えました。

### 5.1 メモを名刺に付けた理由（Issue で保留だった判断）

Issue には「メモを名刺に付けるか会話記録に付けるかは、実装時に決めて PR に書く」とありました。**名刺に付ける**ことにしました。

理由は 2 つです。

**1. 会った場面にひもづかないメモがある。** 「◯◯さんの紹介」「来月また連絡する」は、どの会話に書くか決められません。会話記録の項目にすると、メモを書くために「どの会話か」を選ばせることになります。

**2. 更新する主体が違う。** メモは人が書きます。会話記録の `transcript` / `summary` は Phase 5 以降に機械（ワーカー）が埋めます。**同じ行に置くと、片方の処理がもう片方を壊す余地ができます**（要約の更新がメモを上書きする、など）。

将来「この会話についてのメモ」が欲しくなったら、`notes` に `conversation_id`（NULL 可）を足せば、名刺に付いたメモと会話に付いたメモを両立できます。**今の形は、その拡張を閉ざしていません**。

### 5.2 `body` の上限 ─ 「API は DB と揃える」の例外

これまで「API の文字数の上限は DB の列と揃える」（`CARD-02`）を守ってきましたが、メモでは**揃えませんでした**。

| | 値 |
|---|---|
| DB の列 | `text`（上限なし） |
| API の上限 | 10,000 文字 |

`CARD-02` の目的は、**API は通るのに INSERT で落ちて、原因の分からない 500 になるのを防ぐこと**です。API の方が**厳しい側**にあるぶんには、その問題は起きません。

API 側に上限を設けた理由は 2 つです。

1. **名刺の詳細にメモを含める**ので、1 件が大きいと応答が大きくなる（会話記録の `transcript` で起きた問題。3.1）
2. 手で書くメモが 10,000 文字（およそ 5 ページ）を超えるのは、**貼り付けの事故**を疑う方が自然

「規則をそのまま適用するのではなく、規則の目的に照らして判断する」例になりました。仕様書 `NOTE-02` にも両方の値を書いています。

### 5.3 メモは本文をそのまま詳細に含める

会話記録では `transcript` を一覧・詳細から外しました（3.1）。メモは**本文をそのまま含めます**。

| | 書く主体 | 1 件の大きさ | 詳細に含めるか |
|---|---|---|---|
| `transcript` | 機械（文字起こし） | 数万文字 | 含めない |
| メモの `body` | 人 | 数十〜数百文字 | 含める |

人が手で書くものは短く、**名刺を開いたときにすぐ読みたいもの**です。「全文を見る」を押させる意味がありません。上限（10,000 文字）があるので、応答の大きさにも上限があります。

**同じ「長いテキスト」でも、書く主体と読む場面で扱いが変わる**という整理です。

### 5.4 並び順は `created_at` の降順

会話記録は `met_at`（会った日時）の降順でしたが、メモには会った日時がありません。**登録の新しい順**にしました。

```python
order_by="desc(Note.created_at), desc(Note.id)"
```

ここでも `id` を 2 番目の基準に入れています（Issue #7 以来、毎回同じ理由です）。

### 5.5 一覧のエンドポイントを作らなかった

Issue の完了条件は「`POST /cards/{id}/notes`、`PATCH /notes/{id}`、`DELETE /notes/{id}`」の 3 本で、**メモだけを取る `GET` はありません**。メモは名刺の詳細に含めて返すので、それだけを取る画面が無いためです。

仕様書 `NOTE-11` に「作らない」と明記しました。**「まだ無い」と「作らないと決めた」は別**で、書いておかないと次に読む人が「忘れている」と判断して足してしまいます。

### 5.6 `get_card_with_conversations` を `get_card_detail` に改名した

#13 で作った関数が、メモも読み込むようになりました。名前が実態と合わなくなったので改名しました。

**名前に「何を読むか」を列挙すると、増えるたびに改名が必要になります**（次は `get_card_with_conversations_and_notes_and_tags`…）。「詳細に必要なものを読む」という役割の名前にしておけば、中身が増えても名前は変わりません。

### 5.7 メモの `selectinload` も「壊して」確かめた

#13 で学んだとおり、`selectinload` の付け忘れは「1 枚の名刺では検出できない」ので、**crud から返った `Card` の `notes` に触れて SQL が出ないこと**を見るテストを書きました。

書いたあと、`selectinload(Card.notes)` を外して実行しました。

```
AssertionError: メモに触れたときに SELECT が走った:
['SELECT notes.id, notes.card_id, notes.body, ... FROM notes WHERE %(param_1)s::INTEGER = notes.card_id ...']
```

落ちることを確認してから戻しました。もう 3 回目なので、**テストを書いたら壊してみる**のが習慣になってきました。

### 5.8 動作確認の結果

| 確認 | 結果 |
|---|---|
| `uv run ruff check .` / `format --check` | 成功 |
| `uv run mypy app` | 成功（44 ファイル） |
| `uv run pytest` | 271 件成功（今回追加は 30 件） |
| `uv run alembic check` | 新しい差分なし（モデルとマイグレーションが一致） |

マイグレーション適用後の実物も確認しました。

```
Indexes:
    "pk_notes" PRIMARY KEY, btree (id)
    "ix_notes_card_id" btree (card_id)
Foreign-key constraints:
    "fk_notes_card_id_cards" FOREIGN KEY (card_id) REFERENCES cards(id) ON DELETE CASCADE
```

サーバーを起動し、ユーザー 2 人・名刺 1 枚・メモ 2 件で確認しました。

```
POST   メモ（前後に空白）     → 201  空白が除去されて保存される
GET    /cards/{id}            → notes: ['◯◯さんの紹介', '来月の展示会で再会予定']（登録の新しい順）
                                 項目: body, card_id, created_at, id, updated_at
GET    /cards                 → notes を含む: False
PATCH  本文の更新             → 200
PATCH  body=null              → 422  メモの本文は空にできません
POST   空白だけ               → 422  String should have at least 1 character
POST   存在しない名刺         → 404  名刺が見つかりません (id=999999)
他人が PATCH                  → 404  メモが見つかりません (id=61)
未ログインで POST             → 401  Not authenticated
DELETE メモ                   → 204（本文なし）／ 2 回目 → 404
名刺は残っている              → 200
```

### 5.9 この Issue で学んだこと

- **「どこに付けるか」は、ひもづく対象と更新する主体で決める。** 会った場面にひもづかないメモがあり、人と機械が書く項目を同じ行に置かない。
- **拡張を閉ざさない形を選ぶ。** 後から `conversation_id`（NULL 可）を足せば、会話に付くメモも扱える。
- **規則は目的に照らして適用する。** 「API の上限は DB と揃える」の目的は 500 を防ぐこと。厳しい側にずらすのは目的に反しない。
- **同じ「長いテキスト」でも扱いが違う。** 機械が生成する文字起こしは外に出し、人が書く短いメモは含める。
- **名前に「何を読むか」を列挙しない。** `get_card_with_conversations` は増えるたびに改名が必要になる。
- **「作らないと決めた」ことを書き残す。** 書かないと、次の人が「忘れている」と判断して足す。
- **テストを書いたら壊してみる。** 3 回目。習慣になってきた。

---

## Phase 4 の完了

Issue #11〜#15 がすべて終わり、名刺に会話記録とメモをひもづけられるようになりました。

| Issue | 内容 |
|---|---|
| #11 | `conversations` テーブル（1 対多、`ON DELETE CASCADE`） |
| #12 | 会話記録の API 4 本 |
| #13 | 名刺の詳細に会話記録を含める（`selectinload`） |
| #14 | 「最後に会った日」と、その順の並べ替え（相関副問い合わせ） |
| #15 | メモの API 3 本 |

Phase 4 を通して繰り返し出てきたのは、次の 3 つでした。

1. **同じ事実を 2 か所に書かない。** 持ち主は名刺だけが持ち、「最後に会った日」は計算する。
2. **一覧と詳細で返すものを分ける。** 一覧で要るのは「誰がいるか」だけ。
3. **問い合わせの回数を意識する。** `selectinload`、相関副問い合わせ、そして「テストが本当にそれを守っているか」。

3 つめについては、**書いたテストが何も守っていなかったことに 2 回気づきました**（#13 の N+1、#14 の説明の不正確さ）。確かめる手段（`EXPLAIN`、`before_cursor_execute` での SQL の数え上げ、わざと壊す）を一通り手に入れたのが、この Phase のいちばんの収穫だと思います。

次は Phase 5（アップロードと非同期処理）または Phase 6（AI 処理）です。ストレージ（#18）・ジョブキュー（#21）・名刺画像（#19）は別のメンバーが実装済みなので、録音のアップロード（#20）から先に進むことになります。
