"""次のアクション（next_actions）のエンドポイント（docs/specs/next-actions.md）。

パスの形（メモ・会話記録と同じ考え方。docs/specs/conversations.md CONV-10）:
    登録・会話ごとの一覧は会話の下に置く  POST / GET /conversations/{conversation_id}/next-actions
    編集・削除はアクションを直接指す       PATCH / DELETE /next-actions/{next_action_id}
    会話をまたいだ一覧                    GET /next-actions?status=open

すべてログイン必須。アクションは持ち主を持たないため、会話をたどって確かめる（NACT-01）。
"""

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy.orm.exc import StaleDataError

from app.api.deps import CurrentUser, OwnedConversation
from app.api.idempotency import RequiredIdempotency
from app.crud import next_action as crud_next_action
from app.db.session import DbSession
from app.models.next_action import NextAction
from app.schemas.next_action import (
    NextActionCreate,
    NextActionListItemRead,
    NextActionRead,
    NextActionStatus,
    NextActionUpdate,
)

router = APIRouter(tags=["next-actions"])

_CONVERSATION_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "指定した id の会話記録が存在しない、または他のユーザーの会話記録",
    },
}
_NEXT_ACTION_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "指定した id のアクションが存在しない、または他のユーザーのアクション",
    },
}


def _next_action_not_found(next_action_id: int) -> HTTPException:
    """「アクションが見つからない」の 404。他人のものでも同じ文面にする（NACT-03）。"""
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"次のアクションが見つかりません (id={next_action_id})",
    )


def _owned_next_action(db: DbSession, next_action_id: int, owner_id: int) -> NextAction:
    action = crud_next_action.get_next_action(db, next_action_id, owner_id=owner_id)
    if action is None:
        raise _next_action_not_found(next_action_id)
    return action


@router.post(
    "/conversations/{conversation_id}/next-actions",
    status_code=status.HTTP_201_CREATED,
    responses=_CONVERSATION_NOT_FOUND,
)
def create_next_action(
    conversation: OwnedConversation,
    payload: NextActionCreate,
    db: DbSession,
    idempotency: RequiredIdempotency,
) -> NextActionRead:
    """会話に次のアクションを登録する（NACT-06）。

    Idempotency-Key を必須にする理由（NACT-07、IDEM-03）:
        新しく作る登録の API なので、キーを送らない旧いアプリが無い。
        電波の悪い展示会場で「送れたか分からないので送り直す」と、
        同じアクションが 2 件できてしまうのを防ぐ。
    """
    action = crud_next_action.create_next_action(db, payload, conversation_id=conversation.id)
    idempotency.complete(
        kind="next_action", resource_id=action.id, response_status=status.HTTP_201_CREATED
    )
    return NextActionRead.model_validate(action)


@router.get(
    "/conversations/{conversation_id}/next-actions",
    responses=_CONVERSATION_NOT_FOUND,
)
def list_conversation_next_actions(
    conversation: OwnedConversation, db: DbSession
) -> list[NextActionRead]:
    """会話のアクションを、未完了（期限順）→ 完了済み（新しい順）で返す（NACT-08）。

    ページ分けをしない理由:
        1 回の会話から出る「次にすること」は、多くても数件のため。
    """
    actions = crud_next_action.list_conversation_next_actions(db, conversation.id)
    return [NextActionRead.model_validate(action) for action in actions]


@router.get("/next-actions")
def list_next_actions(
    user: CurrentUser,
    db: DbSession,
    action_status: Annotated[
        NextActionStatus,
        Query(
            alias="status",
            description="open（未完了。既定）か completed（完了済み）",
        ),
    ] = NextActionStatus.OPEN,
    limit: Annotated[int, Query(ge=1, le=100, description="取得する件数の上限（1〜100）")] = 50,
    offset: Annotated[int, Query(ge=0, description="読み飛ばす件数")] = 0,
) -> list[NextActionListItemRead]:
    """会話をまたいで、自分のアクションを返す（NACT-09・NACT-10）。

    1 件ごとに元の会話の手がかり（会った日時・イベント名・参加者の名刺 ID）を付ける理由:
        一覧から「誰との何の話か」が分からないと、アクションだけでは動けない。
        フロントは手元の名刺の一覧と参加者の名刺 ID を突き合わせて名前を出し、
        会話の ID で GET /conversations/{id} を開ける。

    引数名を status にしない理由:
        fastapi の status（HTTP の状態コードの定数）と名前がぶつかる。
        alias で、クエリパラメータの名前だけ status にする。
    """
    actions = crud_next_action.list_next_actions(
        db, owner_id=user.id, status=action_status, limit=limit, offset=offset
    )
    return [NextActionListItemRead.model_validate(action) for action in actions]


@router.patch("/next-actions/{next_action_id}", responses=_NEXT_ACTION_NOT_FOUND)
def update_next_action(
    next_action_id: int, payload: NextActionUpdate, user: CurrentUser, db: DbSession
) -> NextActionRead:
    """内容・期限の編集と、完了・未完了の切り替え（NACT-12〜NACT-14）。

    StaleDataError を 404 にする理由はメモの編集と同じ（確かめた直後に、別の端末が
    アクションか会話を消していた）。
    """
    action = _owned_next_action(db, next_action_id, user.id)
    try:
        updated = crud_next_action.update_next_action(db, action, payload)
    except StaleDataError:
        db.rollback()
        raise _next_action_not_found(next_action_id) from None
    return NextActionRead.model_validate(updated)


@router.delete(
    "/next-actions/{next_action_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_NEXT_ACTION_NOT_FOUND,
)
def delete_next_action(next_action_id: int, user: CurrentUser, db: DbSession) -> None:
    """アクションを削除する（NACT-15）。"""
    action = _owned_next_action(db, next_action_id, user.id)
    crud_next_action.delete_next_action(db, action)
