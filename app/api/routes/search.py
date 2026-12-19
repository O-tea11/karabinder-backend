"""話した内容での名刺の意味検索（GET /search）。

仕様は docs/specs/search.md、理由は docs/23-semantic-search.md。

氏名・会社名での検索（GET /cards?q=）と分けている理由:
    あちらは文字の部分一致で、こちらは意味の近さ。並び順（最近会った順と、近い順）も、
    返す形（名刺だけと、近さと理由つき）も違う。1 つのエンドポイントに q の意味を 2 つ持たせると、
    クライアントが「どちらの検索になったか」を気にすることになる。
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import StringConstraints

from app.api.deps import CurrentUser
from app.core.config import Settings, get_settings
from app.core.embeddings import embed_texts
from app.core.ollama import OllamaError
from app.crud import card as crud_card
from app.db.session import DbSession
from app.schemas.card import CardRead
from app.schemas.search import CardSearchResultRead, SearchMatchRead

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/search", tags=["search"])

# 設定を依存関係で受け取る理由:
#   テストでしきい値を変えられるようにするため（app.dependency_overrides[get_settings]）
SettingsDep = Annotated[Settings, Depends(get_settings)]

# 検索語。前後の空白を除いてから長さを確かめる（SRCH-04）。
# 空白だけの検索語を通すと、「何も探していない」のに何かが返ってくる
SearchQuery = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


@router.get(
    "",
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "検索語をベクトルにできない（Ollama に接続できない など）",
        },
    },
)
def search_cards(
    user: CurrentUser,
    db: DbSession,
    settings: SettingsDep,
    q: Annotated[
        SearchQuery,
        Query(
            description=(
                "検索語。話した内容や課題を言葉で書く（例: 在庫管理に困っている人）。"
                "前後の空白を除いて 1〜200 文字"
            ),
            examples=["在庫管理に困っている人"],
        ),
    ],
    limit: Annotated[int, Query(ge=1, le=50, description="返す名刺の上限（1〜50）")] = 20,
) -> list[CardSearchResultRead]:
    """検索語と意味の近い要約・課題を持つ名刺を、近い順に返す。

    async def にしない理由:
        検索語の変換は Ollama への同期の HTTP 呼び出し（数百ミリ秒〜、モデルの読み込み中は
        数十秒）。def にすると FastAPI がスレッドで実行し、その間もほかのリクエストを受けられる。

    Ollama に繋がらないときに 503 にする理由（SRCH-05）:
        500 だと「サーバーの不具合」に見える。Ollama が動き出せば直るので、
        「時間をおいて送り直す」ことを伝える。
    """
    try:
        # 時間の上限はジョブより短くする（SRCH-14。理由は app/core/config.py）
        [query_vector] = embed_texts(
            [q], settings=settings, timeout_seconds=settings.search_request_timeout_seconds
        )
    except OllamaError:
        logger.exception("検索語をベクトルにできませんでした: %d 文字", len(q))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="意味検索を行えませんでした（時間をおいて送り直してください）",
        ) from None

    hits = crud_card.search_cards_by_meaning(
        db,
        query_vector,
        owner_id=user.id,
        min_similarity=settings.search_min_similarity,
        limit=limit,
    )
    # 検索語の本文はログに出さない（SRCH-02。誰がどんな相手を探しているかを含みうる）
    logger.info("意味検索: %d 文字 / %d 件", len(q), len(hits))
    return [
        CardSearchResultRead(
            card=CardRead.model_validate(hit.card),
            similarity=hit.similarity,
            match=SearchMatchRead.model_validate(
                {"kind": hit.kind, "text": hit.text, "conversation_id": hit.conversation_id}
            ),
        )
        for hit in hits
    ]
