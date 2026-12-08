"""名刺（/cards）のエンドポイント。

このファイルが扱うのは HTTP のことだけ:
    URL とメソッドの対応、ステータスコードの選択、入出力のスキーマ。
    DB 操作は app/crud/card.py に委ねる。
"""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from app.crud import card as crud_card
from app.db.session import DbSession
from app.schemas.card import CardCreate, CardRead, CardUpdate

# prefix を付けると、各関数では "" や "/{card_id}" だけを書けばよい。
# URL を変えるときに触るのがこの 1 行で済む。
# tags は /docs 上でエンドポイントをグループ化する見出しになる。
router = APIRouter(prefix="/cards", tags=["cards"])


@router.post("", status_code=status.HTTP_201_CREATED)
def create_card(payload: CardCreate, db: DbSession) -> CardRead:
    """名刺を登録する。

    引数の型で、値の取得元が決まる:
        payload: CardCreate  → Pydantic のモデルなのでリクエストボディ（JSON）
        db: DbSession        → Depends(get_db) の別名なので DB セッション

    ステータスコードを 201 にする理由:
        200（OK）ではなく 201（Created）は「新しいリソースを作った」という意味。
        クライアントは「作成されたのか、既にあったものが返ったのか」を
        ステータスコードだけで判断できる。

    検証はいつ行われるか:
        この関数が呼ばれる前。氏名が空・255 文字超・項目の型が違うといった
        入力は、FastAPI が 422 とエラー内容の JSON を返して終了する。
        つまりこの関数の中では「検証済みの値が来る」前提で書ける。

    model_validate を明示している理由:
        CardRead は from_attributes=True を持つので、Card をそのまま
        return しても FastAPI が変換してくれる。ここで明示しているのは、
        「DB のモデルから API のスキーマへ変換している」ことを
        コード上で見えるようにするため。
    """
    card = crud_card.create_card(db, payload)
    return CardRead.model_validate(card)


@router.get("")
def list_cards(
    db: DbSession,
    limit: Annotated[
        int,
        Query(
            ge=1,
            le=100,
            description="取得する件数の上限（1〜100）",
        ),
    ] = 50,
    offset: Annotated[
        int,
        Query(
            ge=0,
            description="読み飛ばす件数。2 ページ目は offset=50 で取得する",
        ),
    ] = 0,
) -> list[CardRead]:
    """名刺を新しい順（登録日時の降順）に取得する。

    Query を使う理由:
        引数の型が Pydantic のモデルでも、パスに書いた名前でもない場合、
        FastAPI は自動的にクエリパラメータ（?limit=10&offset=0）として扱う。
        Query() を明示するのは、検証の条件と説明文を付けるため。

    ge / le について:
        ge = greater than or equal（以上）、le = less than or equal（以下）。
        ここで上限を 100 に制限しているのは、?limit=1000000 のような
        リクエストで DB とメモリに負荷がかかるのを防ぐため。
        条件を外れた値は、この関数に入る前に 422 で弾かれる。

    既定値を 50 にしている理由:
        クライアントが limit を付けずに呼んだ場合に、全件を返すのは危険
        （名刺が増えるほど遅くなる）。既定で区切っておく。

    戻り値を list[CardRead] にすると:
        FastAPI が「配列を返す」ことを OpenAPI に記載し、
        フロントの型生成でも CardRead[] になる。
    """
    cards = crud_card.list_cards(db, limit=limit, offset=offset)
    return [CardRead.model_validate(card) for card in cards]


@router.get(
    "/{card_id}",
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "指定した id の名刺が存在しない",
        },
    },
)
def get_card(card_id: int, db: DbSession) -> CardRead:
    """名刺を 1 件取得する。

    card_id の取得元:
        デコレータのパスに書いた "{card_id}" と引数名が一致しているため、
        FastAPI は URL の一部（パスパラメータ）として扱う。
        型が int なので、/cards/abc のような URL は 422 で弾かれる。

    404 を自分で投げている理由:
        crud 層は「見つからない」を None で返す。これを HTTP の言葉
        （404 Not Found）に翻訳するのは route 層の仕事。
        raise すると、この行より後ろは実行されない。

    responses に 404 を書いている理由:
        FastAPI が OpenAPI に自動で載せるのは、関数の型注釈から分かる
        範囲（200 と 422）だけ。raise HTTPException は型注釈に現れないため、
        書かないと /docs に 404 が出てこない。
        フロントは OpenAPI から型を生成するので、
        「404 がありうる」ことを仕様として明示しておく必要がある。
    """
    card = crud_card.get_card(db, card_id)
    if card is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"名刺が見つかりません (id={card_id})",
        )
    return CardRead.model_validate(card)


@router.patch(
    "/{card_id}",
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "指定した id の名刺が存在しない",
        },
    },
)
def update_card(card_id: int, payload: CardUpdate, db: DbSession) -> CardRead:
    """名刺の一部を更新する。

    更新できる項目:
        CardUpdate の全 10 項目。どれでも、いくつでも、好きな組み合わせで
        送れる（氏名だけ・連絡先 2 項目だけ・全項目まとめて、など）。

    PUT ではなく PATCH を使う理由:
        PUT は「送った内容で資源を置き換える」という意味なので、
        送らなかった項目は空になるのが本来の挙動。
        名刺の編集で欲しいのは「変えたい項目だけ送れば、残りは
        そのまま」なので、PATCH が適切。

        たとえば会社名と部署の 2 項目を直す場合:
            PATCH … その 2 項目だけ送る。残りの 8 項目は変わらない
            PUT   … 全 10 項目を送り直す。送り忘れた項目は空になる

        OCR の結果を人が直す画面では、変更した欄だけを送れば済むので、
        通信量も、2 人が同時に編集したときの上書きも減る。

    404 を先に確認する理由:
        存在しない id への編集は「作成」ではなく「間違い」として扱う。
        PATCH で新規作成（upsert）もできる設計にすると、
        id の指定ミスで知らないうちに名刺が増えてしまう。
    """
    card = crud_card.get_card(db, card_id)
    if card is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"名刺が見つかりません (id={card_id})",
        )

    updated = crud_card.update_card(db, card, payload)
    return CardRead.model_validate(updated)
