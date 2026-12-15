"""書き出し（/exports）のエンドポイント（docs/specs/exports.md）。

/cards の下に置かない理由:
    名刺そのものを扱う API ではなく、他のツールに持ち出すための「書き出し」という
    別の役割だから。会話記録だけの書き出しなどを足すときも /exports/... に並べられる
    （docs/16-csv-export.md §2）。
"""

from fastapi import APIRouter, Response, status

from app.api.deps import CurrentUser
from app.core.card_export import build_cards_csv
from app.crud import card as crud_card
from app.db.session import DbSession

router = APIRouter(prefix="/exports", tags=["exports"])


@router.get(
    "/cards.csv",
    # 既定の JSON の応答を OpenAPI に載せない（EXP-07）。
    # 載せたままだと、/docs やフロントの型生成が「JSON が返る」と読んでしまう
    response_class=Response,
    responses={
        status.HTTP_200_OK: {
            "content": {"text/csv": {}},
            "description": "名刺 1 枚を 1 行にした CSV（UTF-8、BOM 付き）",
        },
        status.HTTP_401_UNAUTHORIZED: {"description": "未ログイン、またはトークンが不正"},
    },
)
def export_cards_csv(user: CurrentUser, db: DbSession) -> Response:
    """ログイン中のユーザーの名刺すべてを CSV で返す。

    各行には、名刺の項目に加えて最後に会った日時と最新の会話の要約が入る。
    列・日時の形・数式の打ち消しは app/core/card_export.py、SQL は crud にある。

    付けているヘッダー:
        Content-Disposition: attachment; filename="cards.csv"（EXP-05）
            ブラウザに、画面に表示せずファイルとして保存させる
        Cache-Control: no-store（EXP-05）
            個人情報のまとまりなので、ブラウザやプロキシに保存させない。
            共用の端末で、後から来た人がキャッシュから読めないようにする

    media_type を "text/csv" とだけ書いている理由:
        Starlette は text/ で始まる種類に "; charset=utf-8" を自動で足す（EXP-04）。
    """
    rows = crud_card.list_cards_for_export(db, owner_id=user.id)
    return Response(
        content=build_cards_csv(rows),
        media_type="text/csv",
        headers={
            "Content-Disposition": 'attachment; filename="cards.csv"',
            "Cache-Control": "no-store",
        },
    )
