"""書き出し（/exports）のエンドポイント（docs/specs/exports.md）。

/cards の下に置かない理由:
    名刺そのものを扱う API ではなく、他のツールに持ち出すための「書き出し」という
    別の役割だから。会話記録だけの書き出しなどを足すときも /exports/... に並べられる
    （docs/16-csv-export.md §2）。
"""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response, status

from app.api.deps import CurrentUser
from app.core.card_export import build_cards_csv, jst_day_range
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
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "日付の形式が正しくない、または from が to より後",
        },
    },
)
def export_cards_csv(
    user: CurrentUser,
    db: DbSession,
    # from は Python の予約語なので引数名にできない。alias でクエリパラメータの名前だけ from にする
    met_from: Annotated[
        date | None,
        Query(
            alias="from",
            description="この日以降に会った名刺だけを書き出す（日本時間の日付。この日を含む）",
            examples=["2026-12-01"],
        ),
    ] = None,
    met_to: Annotated[
        date | None,
        Query(
            alias="to",
            description="この日までに会った名刺だけを書き出す（日本時間の日付。この日を含む）",
            examples=["2026-12-31"],
        ),
    ] = None,
) -> Response:
    """ログイン中のユーザーの名刺を CSV で返す。from / to で会った期間を指定できる。

    各行には、名刺の項目に加えて最後に会った日時と最新の会話の要約が入る。
    列・日時の形・数式の打ち消しは app/core/card_export.py、SQL は crud にある。

    会った期間（docs/specs/exports.md §2.1）:
        期間は会話記録の met_at で決める（名刺の登録日ではない）。期間を指定すると、
        その期間に会った名刺だけが出て、最後に会った日時と要約も期間の中の会話から求める。
        date 型で受け取るので、2026/12/01 のような形は関数に入る前に 422 になる（EXP-26）。

    付けているヘッダー:
        Content-Disposition: attachment; filename="cards.csv"（EXP-05）
            ブラウザに、画面に表示せずファイルとして保存させる
        Cache-Control: no-store（EXP-05）
            個人情報のまとまりなので、ブラウザやプロキシに保存させない。
            共用の端末で、後から来た人がキャッシュから読めないようにする

    media_type を "text/csv" とだけ書いている理由:
        Starlette は text/ で始まる種類に "; charset=utf-8" を自動で足す（EXP-04）。
    """
    if met_from is not None and met_to is not None and met_from > met_to:
        # 逆にした期間は「0 件」ではなく入力の誤りとして返す（EXP-25）。
        # 0 件で返すと、日付を取り違えたことに利用者が気付けない
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="from は to 以前の日付にしてください",
        )
    since, before = jst_day_range(met_from, met_to)
    rows = crud_card.list_cards_for_export(db, owner_id=user.id, met_from=since, met_before=before)
    return Response(
        content=build_cards_csv(rows),
        media_type="text/csv",
        headers={
            "Content-Disposition": 'attachment; filename="cards.csv"',
            "Cache-Control": "no-store",
        },
    )
