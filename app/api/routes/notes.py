"""メモ（notes）のエンドポイント。

パスの形（会話記録と同じ考え方。docs/specs/conversations.md CONV-10）:
    追加は名刺の下に置く        POST /cards/{card_id}/notes
    編集・削除はメモを直接指す  PATCH / DELETE /notes/{note_id}

一覧のエンドポイントを作っていない理由:
    メモは名刺の詳細（GET /cards/{id}）に含めて返すので、
    それだけを取る画面が無い。必要になってから足す（NOTE-11）。

すべてログイン必須:
    引数の `user: CurrentUser` がトークンを検証する（app/api/deps.py）。
    メモは持ち主を持たないため、名刺をたどって確かめる。
"""

from typing import Any

from fastapi import APIRouter, HTTPException, status
from sqlalchemy.orm.exc import StaleDataError

from app.api.deps import CurrentUser, OwnedCard
from app.api.idempotency import Idempotency
from app.crud import note as crud_note
from app.db.session import DbSession
from app.schemas.note import NoteCreate, NoteRead, NoteUpdate

router = APIRouter(tags=["notes"])

_CARD_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "指定した id の名刺が存在しない、または他のユーザーの名刺",
    },
}
_NOTE_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "指定した id のメモが存在しない、または他のユーザーのメモ",
    },
}


def _note_not_found(note_id: int) -> HTTPException:
    """「メモが見つからない」の 404。他人のものでも同じ文面にする。"""
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"メモが見つかりません (id={note_id})",
    )


@router.post(
    "/cards/{card_id}/notes",
    status_code=status.HTTP_201_CREATED,
    responses=_CARD_NOT_FOUND,
)
def create_note(
    card: OwnedCard, payload: NoteCreate, db: DbSession, idempotency: Idempotency
) -> NoteRead:
    """名刺にメモを追加する。

    card: OwnedCard について:
        ログインの確認・名刺の取得・持ち主の確認・404 を、依存関係
        （app/api/deps.py の get_owned_card）が行う。
        存在しない名刺・他人の名刺のどちらも 404 になる（CARD-47）。
    """
    note = crud_note.create_note(db, payload, card_id=card.id)
    # 同じ Idempotency-Key で送り直されたら、このメモを返す（#68）
    idempotency.complete(kind="note", resource_id=note.id, response_status=status.HTTP_201_CREATED)
    return NoteRead.model_validate(note)


@router.patch("/notes/{note_id}", responses=_NOTE_NOT_FOUND)
def update_note(note_id: int, payload: NoteUpdate, user: CurrentUser, db: DbSession) -> NoteRead:
    """メモを更新する。

    StaleDataError を 404 にする理由:
        取得してから UPDATE するまでの間に、他の人が同じメモ（または名刺）を
        削除した場合、UPDATE 文が 0 行に一致して SQLAlchemy が
        StaleDataError を投げる。そのままだと 500 になるが、利用者にとっては
        「無いメモを編集しようとした」なので 404 が正しい
        （docs/05-phase3-cards-crud.md 6.4）。
    """
    note = crud_note.get_note(db, note_id, owner_id=user.id)
    if note is None:
        raise _note_not_found(note_id)

    try:
        updated = crud_note.update_note(db, note, payload)
    except StaleDataError:
        db.rollback()
        raise _note_not_found(note_id) from None

    return NoteRead.model_validate(updated)


@router.delete(
    "/notes/{note_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_NOTE_NOT_FOUND,
)
def delete_note(note_id: int, user: CurrentUser, db: DbSession) -> None:
    """メモを削除する。

    204（本文なし）を返す理由と、確認した直後に行が消えていた場合の扱いは、
    名刺・会話記録の削除と同じ（docs/05-phase3-cards-crud.md 6.1・6.4）。
    """
    note = crud_note.get_note(db, note_id, owner_id=user.id)
    if note is None:
        raise _note_not_found(note_id)

    crud_note.delete_note(db, note)
