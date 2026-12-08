# Phase 4: 会話記録

名刺に「誰とどんな話をしたか」をひもづけて残すための実装です。Issue ごとに節を追加していきます。

| Issue | 内容 | 状態 |
|---|---|---|
| #11 | `conversations` テーブルを追加する | 完了 |
| #12 | 名刺に会話記録を追加・取得できるようにする | 完了 |
| #13 | 名刺の詳細に会話記録を含めて返す | 未着手 |
| #14 | 名刺一覧に「最後に会った日」を含めて、その順に並べる | 未着手 |
| #15 | 名刺にメモを追加・編集・削除できるようにする | 未着手 |

仕様は [specs/conversations.md](./specs/conversations.md) にあります。このドキュメントには「なぜそうしたか」を書きます。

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

### 次（Issue #13）

`GET /cards/{id}` の応答に会話記録を含めて返します。ここで #11 の `Card.conversations` が活きますが、**N+1 問題**（名刺 1 件ごとに会話記録を引く問い合わせが増える）を避けるための読み込み方（`selectinload` など）を考える必要があります。
