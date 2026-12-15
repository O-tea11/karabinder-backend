"""タグのエンドポイント（/tags と /cards/{id}/tags。docs/specs/tags.md §3）。

付ける・外すは名刺の下に置き、自分のタグの一覧は /tags に置く:
    付ける・外すは「この名刺に」という操作なので、名刺の URL の下にする
    （メモの追加 /cards/{id}/notes と同じ考え方）。一覧は名刺によらない。

prefix を付けていない理由:
    /tags と /cards/{id}/tags の 2 種類のパスがあるため（notes.py と同じ）。
"""

from typing import Any

from fastapi import APIRouter, HTTPException, Response, status

from app.api.deps import CurrentUser, OwnedCard
from app.crud import tag as crud_tag
from app.db.session import DbSession
from app.schemas.tag import TagAttach, TagRead

router = APIRouter(tags=["tags"])

_CARD_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {"description": "名刺が存在しない、または他のユーザーの名刺"},
}


def _tag_not_found(tag_id: int) -> HTTPException:
    """「タグが見つからない」の 404（TAG-19）。

    付いていない・存在しない・他のユーザーのタグを、同じ文面にする。
    他のユーザーのタグの ID が存在するかどうかを、応答から知られないようにするため
    （名刺の 404 と同じ考え方。docs/09-authorization.md §4）。
    """
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"タグが見つかりません (id={tag_id})",
    )


@router.get("/tags")
def list_tags(user: CurrentUser, db: DbSession) -> list[TagRead]:
    """自分のタグをすべて、名前の順に返す（TAG-10〜TAG-12）。

    どの名刺にも付いていないタグも含める。画面でタグを選ぶ候補に使うため。
    ページ分けをしない理由: 1 人が使うタグは多くても数十個で、候補は全部見せたい。
    """
    return [TagRead.model_validate(tag) for tag in crud_tag.list_tags(db, owner_id=user.id)]


@router.post(
    "/cards/{card_id}/tags",
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_200_OK: {"model": TagRead, "description": "もう付いていた（何も変わらない）"},
        **_CARD_NOT_FOUND,
    },
)
def attach_tag(card: OwnedCard, payload: TagAttach, db: DbSession, response: Response) -> TagRead:
    """名刺にタグを付ける。その名前のタグが無ければ作る（TAG-13〜TAG-16）。

    ID ではなく名前を受け取る理由:
        入力欄に名前を打てば付く形にするため。利用者が先に「タグを作る」操作を
        しなくて済む（docs/17-card-tags.md §3）。

    201 と 200 を分ける理由（TAG-14）:
        新しく付けたのか、もう付いていたのかを、フロントがステータスコードだけで
        判断できるようにする。どちらもエラーではないので、もう付いていても 4xx にしない
        （同じ操作を 2 回送っても結果が同じ。スマホで二度押しされても困らない）。

    response: Response を引数で受け取る理由:
        ステータスコードを処理の結果で変えるため。FastAPI はこの Response に
        設定した status_code を、返したモデルの応答に使う。
    """
    tag, attached = crud_tag.attach_tag(db, card, payload.name)
    if not attached:
        response.status_code = status.HTTP_200_OK
    return TagRead.model_validate(tag)


@router.delete(
    "/cards/{card_id}/tags/{tag_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": (
                "名刺が存在しない・他のユーザーの名刺、またはタグがその名刺に付いていない"
            ),
        },
    },
)
def detach_tag(card: OwnedCard, tag_id: int, db: DbSession) -> None:
    """名刺からタグを外す。タグそのものは消さない（TAG-17〜TAG-21）。

    名刺の確認（OwnedCard）がタグの確認より先に行われるので、他のユーザーの名刺なら
    タグが何であっても名刺の 404 になる（TAG-18）。
    """
    if not crud_tag.detach_tag(db, card, tag_id):
        raise _tag_not_found(tag_id)
