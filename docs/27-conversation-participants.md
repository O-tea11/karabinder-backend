# Phase 6: 1 つの会話に複数の参加者

Issue #67 で、会話記録を「名刺 1 枚にひもづくもの」から「複数の名刺が参加するもの」に変えました。
仕様は [specs/conversation-participants.md](./specs/conversation-participants.md) にあります。ここには、なぜその形にしたかを書きます。

扱うこと:

1. 1 対多から多対多へ（なぜ `card_id` を残さなかったか）
2. 持ち主を会話に持たせた理由
3. 列を消す移行を 4 段階に分けた理由
4. 「最後の 1 人」を外すときの確認をどこに置くか
5. 互換のための `card_id` を、列でもモデルの property でもなく出力スキーマで作った理由
6. 参加関係を経由する問い合わせで踏んだ罠（自動相関）

---

## 1. 1 対多から多対多へ

これまでの形は単純でした。

```
cards 1 ──< conversations      （conversations.card_id）
```

名刺交換が 2 枚以上あった会話は、この形では表せません。相手ごとに会話記録を作ると、同じ録音・同じ文字起こし・同じ要約が 2 つでき、片方だけ編集されると食い違います。

そこで中間テーブルを挟みました。

```
cards >──< conversations       （conversation_participants）
```

### `card_id` を残さなかった理由

「1 人目は `conversations.card_id`、2 人目以降は参加者の表」という折衷案も考えました。既存の問い合わせをほとんど直さずに済みます。

採りませんでした。1 人目の名刺が 2 か所に書かれることになり、

- 参加者の表から 1 人目を外したのに `card_id` が残る
- `card_id` を書き換えたのに参加者の表が古い

が起こりえます。どちらが正かを決めるルールを足すより、**書く場所を 1 つにする**方が、あとから読んだ人が間違えません。列を消したので、古い書き方（`Conversation.card_id`）は実行時に落ちます。黙って 0 件を返すより、落ちた方が気づけます（§5 も参照）。

---

## 2. 持ち主を会話に持たせた

これまで、会話記録は持ち主（`owner_id`）を持たず、「名刺をたどれば分かる」としていました（[specs/conversations.md](./specs/conversations.md) `CONV-03`）。

```sql
SELECT ... FROM conversations
JOIN cards ON cards.id = conversations.card_id
WHERE conversations.id = :id AND cards.owner_id = :owner_id
```

#67 では**参加者が 0 人になりうる**ので、この方法が成り立ちません。相手の名刺を消したあとも「何を話したか」は残すと決めた（`PART-13`）以上、名刺のない会話が存在します。たどる先が無いと、

- 他のユーザーから見えないことを保証できない
- 未割当の会話を一覧に出せない（誰のものか分からない）

ため、`conversations.owner_id` を足しました。**持ち主は、他人に見せないための軸**なので、参照先が消えうる経路に頼らない方が安全です。

名刺の持ち主（`cards.owner_id`）と重複しますが、片方が消えても残る値なので、重複を受け入れました。

---

## 3. 列を消す移行を 4 段階に分けた

`alembic revision --autogenerate` が作ったのは、だいたい次のものです。

```python
op.create_table("conversation_participants", ...)
op.add_column("conversations", sa.Column("owner_id", sa.Integer(), nullable=False))
op.drop_column("conversations", "card_id")
```

このままでは、会話が 1 件でもある DB で失敗します。

| 問題 | 何が起きるか |
|---|---|
| `owner_id` を NOT NULL で足す | 既存の行に入れる値が無く、その場で失敗する |
| `card_id` をそのまま落とす | 「どの名刺が参加していたか」が消える |

autogenerate が見ているのは**モデルと DB の形の差**だけで、データをどう移すかは知りません。そこで順番を自分で書きました。

1. 参加者の表を作る
2. 既存の会話 1 件につき、今の `card_id` を参加者として入れる
3. `owner_id` を NULL 可で足し、名刺の持ち主で埋めてから NOT NULL にする
4. `card_id` を落とす

人物（#66）の移行では「名刺 1 枚につき人物を 1 人作る」ために 1 件ずつ `INSERT ... RETURNING` していましたが、今回は入れる値が既にある `users.id` なので、結合して 1 文で埋められます。

```sql
UPDATE conversations SET owner_id = cards.owner_id
FROM cards WHERE cards.id = conversations.card_id
```

### `downgrade` で失われるもの

戻すと `conversations.card_id`（NOT NULL）に戻るので、

- **複数人の会話** … 参加者のうちいちばん小さい名刺 ID だけが残る
- **参加者 0 人の会話** … そもそも表せないので、削除する

ことになります。これは「元に戻せない変更がある」ということなので、`downgrade` の docstring と仕様（`PART-11`）に明記しました。戻せないことより、**戻したときに何が起きるかが書いていない**ことの方が危険です。

---

## 4. 「最後の 1 人」を外すときの確認

参加者を 0 人にする操作は、押し間違いが起きやすい割に、画面からは「会話が消えた」ように見えます。そこで確認を求めることにしました。置き場所は操作によって変えています。

| 操作 | 確認の置き場所 | 理由 |
|---|---|---|
| `PUT /conversations/{id}/participants` | 本文の `keep_unassigned` | もともと本文がある。項目を 1 つ足すだけで済む |
| `DELETE /cards/{card_id}` | 問い合わせ文字列 `?keep_unassigned=true` | DELETE に本文を付けるのは、通る経路（プロキシ・クライアント）によっては落ちる |

名刺の削除では、確認を求める前に**どの会話が未割当になるか**を返します。

```json
{"code":"last_participant","detail":"参加者のいない会話として残しますか","conversation_ids":[31]}
```

`raise HTTPException(detail=...)` だと本文が `{"detail": {...}}` と 1 段深くなるので、応答を自分で組み立てました（`JSONResponse`）。その際、FastAPI は「204 を宣言したエンドポイントが本文のある型を返す」ことを起動時に拒むので、戻り値の型を `Response` にしています。**型の宣言が、返せる応答の形を決めている**という例です。

---

## 5. 互換の `card_id` をどこで作るか

旧いアプリは会話の応答に `card_id` があることを前提にしています。フロントからの提案は「参加者のうち最小の名刺 ID を返し、参加者がいなければ `null`」で、これに従いました（`PART-35`）。

置き場所を 3 つ考えました。

| 案 | 問題 |
|---|---|
| DB の列として残す | §1 のとおり、同じことが 2 か所に書かれる |
| モデルの `@property` にする | **`Conversation.card_id == 1` と書けてしまう** |
| 出力スキーマで組み立てる | （採用） |

2 番目は実際に書いてから気づきました。SQLAlchemy のモデルでクラス属性を参照すると、列なら「SQL の条件」になりますが、ただの property なら **property オブジェクトと数値の比較**になります。結果は `False` で、`WHERE false` の問い合わせが黙って 0 件を返します。例外も警告も出ません。

```python
# 列なら条件になる。property だと False になり、0 件が返る
select(func.count()).select_from(Conversation).where(Conversation.card_id == card.id)
```

実際、移行したテストの 1 つがこの書き方のままで、**何も確かめずに通っていました**。列を消して property も置かなければ、古い書き方は `AttributeError` で落ちます。失敗する方が安全なので、モデルには参加名刺の ID（`participant_card_ids`）だけを置き、互換の値は Pydantic の `model_validator(mode="after")` で埋めています。

名刺の詳細や名刺の下の一覧では、`card_id` を**その名刺の ID** に差し替えます（`PART-36`）。名刺 15 の画面を開いているのに `card_id` が 7（同じ会話の別の参加者）だと、クライアントは「今見ている名刺の会話か」を判断できないためです。差し替えは `model_copy(update=...)` で行い、検証済みの形を壊さないようにしています。

---

## 6. 参加関係を経由する問い合わせの罠（自動相関）

「名刺ごとの最後に会った日」は、名刺の行ごとに評価される相関副問い合わせです。

```python
select(func.max(Conversation.met_at))
.join(ConversationParticipant, ConversationParticipant.conversation_id == Conversation.id)
.where(ConversationParticipant.card_id == Card.id)
.scalar_subquery()
```

これを実行すると、次の例外が出ました。

```
InvalidRequestError: Select statement '...' returned no FROM clauses due to auto-correlation;
specify correlate(<tables>) to control correlation manually.
```

SQLAlchemy は、副問い合わせの FROM に「外側にもある表」が現れると、それを自動で外します（相関副問い合わせとして扱うため）。`card_id` が無かった頃は外側にあるのが `cards` だけだったので、自動でうまくいっていました。参加関係を結合したことで候補が増え、**外した結果 FROM が 1 つも残らない**と判断されたのが上の例外です。

直し方は、外したい表を自分で指定することです。

```python
.correlate(Card)      # 外すのは cards だけ。conversations と参加関係は FROM に残す
```

同じことが「この名刺を消すと参加者が 0 人になる会話」を探す問い合わせでも起きました。こちらは外側も内側も `conversation_participants` を使うので、`.correlate(Conversation)` を付けています。

**自動で決めてくれる仕組みは、入力が増えると決め方が変わる**という例でした。エラーメッセージが「どう直すか」まで書いてくれたので助かりましたが、黙って違う SQL になっていたら気づけなかったはずです。

---

## 参考

- 仕様: [specs/conversation-participants.md](./specs/conversation-participants.md)
- 会話記録そのもの: [specs/conversations.md](./specs/conversations.md)、[10-phase4-conversations.md](./10-phase4-conversations.md)
- 同じ人物の名刺をまとめる: [specs/people.md](./specs/people.md)、[26-people.md](./26-people.md)
- 行のロックの使い分け（`FOR UPDATE` と `FOR NO KEY UPDATE`）: [24-pain-point-clusters.md](./24-pain-point-clusters.md) §4
- SQLAlchemy の相関副問い合わせ: [Correlated Subquery Relationship Hybrid](https://docs.sqlalchemy.org/en/20/orm/queryguide/select.html)（`correlate()` の説明）
