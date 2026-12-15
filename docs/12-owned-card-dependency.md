# 名刺の存在と持ち主の確認を依存関係にまとめる

Issue #53。機能の追加ではなく、重複を減らす変更です。

## 1. 何が重複していたか

「名刺を取得して、無ければ 404」という処理が、route の 3 ファイル・7 か所にありました。

```python
card = crud_card.get_card(db, card_id, owner_id=user.id)
if card is None:
    raise _card_not_found(card_id)
```

| ファイル | 箇所 |
|---|---|
| `app/api/routes/cards.py` | 編集・削除・画像の保存・画像の取得（4） |
| `app/api/routes/conversations.py` | 会話記録の追加・一覧（2） |
| `app/api/routes/notes.py` | メモの追加（1） |

`_card_not_found()` の定義も 3 ファイルにあり、`「名刺が見つかりません (id=...)」` の文面が 3 か所に書かれていました。

Issue #9 で `cards.py` の中の複製を 1 つにまとめたとき、理由を「**文面がばらつくと、フロントが「どのエンドポイントから来た 404 か」で表示を分けたくなる**」と書きました。会話記録（#12）とメモ（#15）が増えたことで、同じ理由がファイルをまたいで当てはまる状態になっていました。

**放っておくと増え続ける**のが問題です。タグ（#28）、会話記録の添付、エクスポート（#35）と、名刺にひもづく機能はこれから何本も増えます。

## 2. 依存関係にまとめる

FastAPI の `Depends` は「エンドポイントが必要とする値を、別の関数に用意させる」仕組みです。これまで `CurrentUser`（ログイン中のユーザー）や `DbSession`（DB セッション）で使ってきたものと同じです。

```python
def get_owned_card(card_id: int, user: CurrentUser, db: DbSession) -> Card:
    card = crud_card.get_card(db, card_id, owner_id=user.id)
    if card is None:
        raise card_not_found(card_id)
    return card


OwnedCard = Annotated[Card, Depends(get_owned_card)]
```

route はこうなります。

```python
# 変更前
def create_note(card_id: int, payload: NoteCreate, user: CurrentUser, db: DbSession) -> NoteRead:
    card = crud_card.get_card(db, card_id, owner_id=user.id)
    if card is None:
        raise _card_not_found(card_id)
    note = crud_note.create_note(db, payload, card_id=card_id)
    return NoteRead.model_validate(note)

# 変更後
def create_note(card: OwnedCard, payload: NoteCreate, db: DbSession) -> NoteRead:
    note = crud_note.create_note(db, payload, card_id=card.id)
    return NoteRead.model_validate(note)
```

`user: CurrentUser` も消えています。ログインの確認は依存関係の連鎖（`get_owned_card` が `CurrentUser` に依存している）で行われるため、route が直接受け取る必要がなくなりました。

**書き忘れが起きなくなる**のが大きい点です。これまでは「新しいエンドポイントで確認を書き忘れる」と、他人の名刺を触れてしまいました。いまは引数に `card: OwnedCard` と書いた時点で確認が済んでいます。これは認証を `CurrentUser` 1 か所に寄せた理由（`AUTH-17`）と同じ考え方です。

## 3. `card_id` を引数から外しても大丈夫なのか

route の引数から `card_id: int` を外しました。URL には `{card_id}` が残っているので、**仕様から消えていないか**が心配になります。消えると、フロントが URL を組み立てられなくなります。

FastAPI は依存関係の引数も「どこから来る値か」を解決します。`get_owned_card` の `card_id: int` は、`{card_id}` を持つパスのパスパラメータとして扱われます。生成された仕様を確認しました。

```
GET    /cards/{card_id}                  params=['card_id'] responses=['200','404','422']
PATCH  /cards/{card_id}                  params=['card_id'] responses=['200','404','422']
DELETE /cards/{card_id}                  params=['card_id'] responses=['204','404','422','503']
POST   /cards/{card_id}/conversations    params=['card_id'] responses=['201','404','422']
GET    /cards/{card_id}/conversations    params=['card_id'] responses=['200','404','422']
POST   /cards/{card_id}/notes            params=['card_id'] responses=['201','404','422']
POST   /cards/{card_id}/image            params=['card_id'] responses=['200','404','413','415','422','503']
GET    /cards/{card_id}/image            params=['card_id'] responses=['200','404','422','503']
```

すべて残っています。テストでも固定しました（`test_card_id_stays_in_the_openapi_parameters`）。

なお、**依存関係が投げる 404 は自動では仕様に載りません**。`raise HTTPException` が route の型注釈に現れないのと同じ理由です（`docs/05-phase3-cards-crud.md` 6.4）。各エンドポイントの `responses={404: ...}` はそのまま残してあります。

## 4. 1 つだけ挙動が変わった ─ 検証の順番

確認の場所が「route の中」から「依存関係」に移ったことで、**本文の検証より先に 404 が返る**ようになりました。

実際に確かめました（存在しない名刺に、日時として読めない値を送る）。

```
変更前（main）         POST /cards/999999/conversations {"met_at":"こわれた日時"} → 422
変更後（この PR）      同じリクエスト                                              → 404
```

FastAPI は依存関係を解決する段階で `get_owned_card` を呼び、そこで例外が飛ぶため、本文の検証まで進みません。

**404 の方が適切だと判断しました。** 触れない名刺について「本文のどこが悪いか」を答える必要がありません。他人の名刺に 403 ではなく 404 を返す方針（`CARD-47`、存在自体を知らせない）と向きが揃います。

フロント側は正しい本文を送る限りこの違いに出会いません（エラーの経路だけの違いです）。仕様書に `CARD-65` として書き、テストでも固定しました。

**「重複を消すだけ」のつもりの変更で挙動が変わった**のが今回の学びです。差分を見るだけでは気づけず、**変更前と変更後を同じ入力で動かして比べて**初めて分かりました。

## 5. 残した重複

`get_card_detail`（名刺の詳細。会話記録とメモも読む）を使う `GET /cards/{card_id}` は、依存関係に寄せていません。**読み込む内容が違う**ためです。

```python
card = crud_card.get_card_detail(db, card_id, owner_id=user.id)
if card is None:
    raise card_not_found(card_id)
```

`OwnedCard` を使うと `get_card`（会話記録とメモを読まない）で 1 回、そのあと詳細用にもう 1 回取得することになり、**問い合わせが増えます**。重複を消すために無駄な問い合わせを足すのは逆です。

404 の組み立て（`card_not_found`）だけは共通のものを使っているので、文面は 1 か所です。

## 6. 動作確認の結果

| 確認 | 結果 |
|---|---|
| `uv run ruff check .` / `format --check` | 成功 |
| `uv run mypy app` | 成功（44 ファイル） |
| `uv run pytest` | 300 件成功（今回追加は 29 件。既存の 271 件はそのまま） |
| `uv run alembic check` | 新しい差分なし（DB は触っていない） |
| OpenAPI | 8 本すべてで `card_id` と 404 が残っていることを確認 |

**既存のテストがそのまま通ることが、この変更の第一の基準**です。機能を変えていないので、271 件が落ちないことが「壊していない」ことの証明になります。

## 7. この変更で学んだこと

- **同じ確認が 3 ファイルに増えたら、依存関係に寄せる。** 増え続ける前にやる。
- **引数に書いた時点で確認が済む形にすると、書き忘れが起きない。** 認証（`CurrentUser`）と同じ考え方。
- **依存関係の引数もパスパラメータとして解決される。** route から外しても仕様から消えない（確認して、テストで固定した）。
- **依存関係が投げる応答も `responses=` に書く。** 自動では載らない。
- **「重複を消すだけ」でも挙動が変わりうる。** 変更前と変更後を同じ入力で走らせて比べる。
- **重複を消すために問い合わせを増やさない。** 読み込む内容が違うものは、無理に寄せない。
