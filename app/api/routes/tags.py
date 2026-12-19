"""タグのエンドポイント（/tags と /cards/{id}/tags。docs/specs/tags.md §3）。

付ける・外すは名刺の下に置き、自分のタグの一覧は /tags に置く:
    付ける・外すは「この名刺に」という操作なので、名刺の URL の下にする
    （メモの追加 /cards/{id}/notes と同じ考え方）。一覧は名刺によらない。

名前の変更と削除は /tags/{tag_id} に置く:
    名刺によらず、タグそのものに対する操作だから。
    名刺から外す（DELETE /cards/{id}/tags/{tag_id}）と、タグを消す（DELETE /tags/{tag_id}）は
    URL で区別する。前者はその名刺だけ、後者は付いていたすべての名刺から外れる。

prefix を付けていない理由:
    /tags と /cards/{id}/tags の 2 種類のパスがあるため（notes.py と同じ）。
"""

from typing import Any

from fastapi import APIRouter, HTTPException, Response, status

from app.api.deps import CurrentUser, OwnedCard, OwnedConversation
from app.crud import tag as crud_tag
from app.db.session import DbSession
from app.models.tag import Tag
from app.schemas.tag import TagAttach, TagRead, TagUpdate

router = APIRouter(tags=["tags"])

_CARD_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {"description": "名刺が存在しない、または他のユーザーの名刺"},
}

_CONVERSATION_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "会話記録が存在しない、または他のユーザーの会話記録",
    },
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


def _get_owned_tag(db: DbSession, tag_id: int, owner_id: int) -> Tag:
    """ログイン中のユーザーのタグを取得する。無い・他のユーザーのタグなら 404（TAG-38, TAG-41）。

    名刺の OwnedCard のような依存関係にしていない理由:
        使うのは名前の変更と削除の 2 か所だけで、増える予定も無い。
        2 か所なら、関数を呼ぶ方が処理の流れを追いやすい。
    """
    tag = crud_tag.get_tag(db, tag_id, owner_id=owner_id)
    if tag is None:
        raise _tag_not_found(tag_id)
    return tag


@router.patch(
    "/tags/{tag_id}",
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "タグが存在しない、または他のユーザーのタグ"},
        status.HTTP_409_CONFLICT: {"description": "自分の別のタグに同じ名前がある"},
    },
)
def rename_tag(tag_id: int, payload: TagUpdate, user: CurrentUser, db: DbSession) -> TagRead:
    """タグの名前を変える。付いていたすべての名刺で新しい名前になる（TAG-32〜TAG-38）。

    すでにある名前への変更を 409 で断る理由（TAG-35）:
        2 つのタグを 1 つにまとめる案もあるが、利用者の気付かないうちに 2 つの
        タグが合わさり、取り消しが効かない。断って、利用者に選ばせる。
    """
    tag = _get_owned_tag(db, tag_id, user.id)
    try:
        renamed = crud_tag.rename_tag(db, tag, payload.name)
    except crud_tag.TagNameConflictError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="同じ名前のタグがすでにあります",
        ) from None
    return TagRead.model_validate(renamed)


@router.delete(
    "/tags/{tag_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "タグが存在しない、または他のユーザーのタグ"},
    },
)
def delete_tag(tag_id: int, user: CurrentUser, db: DbSession) -> None:
    """タグを削除する。付いていたすべての名刺から外れ、名刺は残る（TAG-39〜TAG-41）。"""
    crud_tag.delete_tag(db, _get_owned_tag(db, tag_id, user.id))


@router.post(
    "/conversations/{conversation_id}/tags",
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_200_OK: {"model": TagRead, "description": "もう付いていた（何も変わらない）"},
        **_CONVERSATION_NOT_FOUND,
    },
)
def attach_conversation_tag(
    conversation: OwnedConversation, payload: TagAttach, db: DbSession, response: Response
) -> TagRead:
    """会話にタグを付ける。その名前のタグが無ければ作る（CTAG-08〜CTAG-11）。

    名刺のタグ（POST /cards/{card_id}/tags）と同じ形にしている理由:
        フロントから見て、付ける相手が違うだけで操作は同じ。
        入力（名前）も、201 と 200 の使い分けも揃えておくと、
        画面の実装を 1 つにできる。

    名刺のタグとは別に保存される（CTAG-03）:
        同じ名前のタグを名刺にも会話にも付けられるが、別のつながりとして記録される。
        会話のタグを外しても、名刺のタグは残る。
    """
    tag, attached = crud_tag.attach_conversation_tag(db, conversation, payload.name)
    if not attached:
        response.status_code = status.HTTP_200_OK
    return TagRead.model_validate(tag)


@router.delete(
    "/conversations/{conversation_id}/tags/{tag_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": (
                "会話記録が存在しない・他のユーザーの会話記録、またはタグがその会話に付いていない"
            ),
        },
    },
)
def detach_conversation_tag(conversation: OwnedConversation, tag_id: int, db: DbSession) -> None:
    """会話からタグを外す。タグそのものは消さない（CTAG-12・CTAG-13）。

    会話の確認（OwnedConversation）がタグの確認より先に行われるので、
    他のユーザーの会話記録なら、タグが何であっても会話の 404 になる（CTAG-14）。
    """
    if not crud_tag.detach_conversation_tag(db, conversation, tag_id):
        raise _tag_not_found(tag_id)
