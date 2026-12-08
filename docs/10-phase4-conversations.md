# Phase 4: 会話記録

名刺に「誰とどんな話をしたか」をひもづけて残すための実装です。Issue ごとに節を追加していきます。

| Issue | 内容 | 状態 |
|---|---|---|
| #11 | `conversations` テーブルを追加する | 完了 |
| #12 | 名刺に会話記録を追加・取得できるようにする | 未着手 |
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

### 次（Issue #12）

`POST /cards/{card_id}/conversations`（追加）と `GET /cards/{card_id}/conversations`（一覧）を実装します。名刺の持ち主がログイン中のユーザーであることを確かめる必要があるため、#17 で入った認可の仕組みを使います。
