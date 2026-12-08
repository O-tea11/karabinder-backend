"""名刺（/cards）のエンドポイント。

このファイルが扱うのは HTTP のことだけ:
    URL とメソッドの対応、ステータスコードの選択、入出力のスキーマ。
    DB 操作は app/crud/card.py に委ねる。
"""

from fastapi import APIRouter, status

from app.crud import card as crud_card
from app.db.session import DbSession
from app.schemas.card import CardCreate, CardRead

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
