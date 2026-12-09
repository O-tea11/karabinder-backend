"""会話記録（conversations）のエンドポイント。

パスの形:
    追加・一覧は名刺の下に置く     POST / GET  /cards/{card_id}/conversations
    編集・削除は会話記録を直接指す  PATCH / DELETE  /conversations/{conversation_id}

追加・一覧を名刺の下に置く理由:
    「どの名刺の会話記録か」が必ず要る操作なので、URL に出す。
    POST /conversations に card_id を本文で送る形にすると、
    URL だけでは何に対する操作か分からず、権限の確認も本文を読むまで
    決まらない。

編集・削除を名刺の下に置かない理由:
    会話記録の id は全体で一意なので、card_id は要らない。
    /cards/{card_id}/conversations/{conversation_id} にすると、
    URL の 2 つの id が食い違う場合（他人の名刺の id を書く、
    無関係な名刺の id を書く）の扱いを決めなければならなくなる。

すべてログイン必須:
    引数の `user: CurrentUser` がトークンを検証する（app/api/deps.py）。
    会話記録は持ち主を持たないため、名刺をたどって
    「ログイン中のユーザーのものか」を確かめる（docs/specs/conversations.md 第 5 章）。
"""

from typing import Any

from fastapi import APIRouter, HTTPException, status
from sqlalchemy.orm.exc import StaleDataError

from app.api.deps import CurrentUser
from app.crud import card as crud_card
from app.crud import conversation as crud_conversation
from app.db.session import DbSession
from app.schemas.conversation import (
    ConversationCreate,
    ConversationRead,
    ConversationSummaryRead,
    ConversationUpdate,
)

router = APIRouter(tags=["conversations"])

# 404 の説明は 2 本ずつ同じものを使うので、変数にまとめる。
#
# 型注釈を明示している理由:
#   注釈が無いと mypy は dict[int, dict[str, str]] と推論するが、
#   FastAPI が求めるのは dict[int | str, dict[str, Any]]。
#   dict は「中身の型を書き換えられる」ため、より狭い型の dict を
#   渡すことは許されない（不変性）。注釈で求められる型を宣言しておく。
_CARD_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "指定した id の名刺が存在しない、または他のユーザーの名刺",
    },
}
_CONVERSATION_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "指定した id の会話記録が存在しない、または他のユーザーの会話記録",
    },
}


def _card_not_found(card_id: int) -> HTTPException:
    """「名刺が見つからない」の 404。

    他人の名刺でも同じ文面にする（存在自体を知らせない。CARD-47）。
    文面を app/api/routes/cards.py と揃えているのは、
    クライアントが「どのエンドポイントから来た 404 か」で
    表示を分けなくて済むようにするため。
    """
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"名刺が見つかりません (id={card_id})",
    )


def _conversation_not_found(conversation_id: int) -> HTTPException:
    """「会話記録が見つからない」の 404。他人のものでも同じ文面にする。"""
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"会話記録が見つかりません (id={conversation_id})",
    )


@router.post(
    "/cards/{card_id}/conversations",
    status_code=status.HTTP_201_CREATED,
    responses=_CARD_NOT_FOUND,
)
def create_conversation(
    card_id: int,
    payload: ConversationCreate,
    user: CurrentUser,
    db: DbSession,
) -> ConversationRead:
    """名刺に会話記録を追加する。

    先に名刺を取得している理由:
        存在と持ち主の確認を同時に済ませられる。
        確認せずに INSERT すると、他人の名刺に書き込めてしまう
        （外部キーは「その名刺があるか」しか見ない）。

    存在しない名刺・他人の名刺のどちらも 404 にする:
        403 にすると「その id の名刺は存在する」ことが分かってしまう
        （CARD-47 と同じ考え方）。
    """
    card = crud_card.get_card(db, card_id, owner_id=user.id)
    if card is None:
        raise _card_not_found(card_id)

    conversation = crud_conversation.create_conversation(db, payload, card_id=card_id)
    return ConversationRead.model_validate(conversation)


@router.get("/cards/{card_id}/conversations", responses=_CARD_NOT_FOUND)
def list_conversations(
    card_id: int, user: CurrentUser, db: DbSession
) -> list[ConversationSummaryRead]:
    """名刺の会話記録を新しい順に取得する。文字起こしは含まない。

    0 件でも 404 にしない理由:
        「この名刺の会話記録の一覧」は名刺がある限り存在していて、
        その中身が空であるだけ。名刺そのものが無い場合だけ 404 にする
        （名刺の一覧と同じ考え方。CARD-20）。

    文字起こしを含めない理由:
        transcript は上限のない列で、1 時間の会話なら数万文字になる。
        一覧に含めると応答の大きさに上限が無くなる（実測で約 3.0 MB）。
        一覧で読むのは要約なので、全文は 1 件取得で返す
        （docs/10-phase4-conversations.md 3.1）。
    """
    card = crud_card.get_card(db, card_id, owner_id=user.id)
    if card is None:
        raise _card_not_found(card_id)

    conversations = crud_conversation.list_conversations(db, card_id=card_id)
    return [ConversationSummaryRead.model_validate(c) for c in conversations]


@router.get("/conversations/{conversation_id}", responses=_CONVERSATION_NOT_FOUND)
def get_conversation(conversation_id: int, user: CurrentUser, db: DbSession) -> ConversationRead:
    """会話記録を 1 件取得する。文字起こしの全文を含む。

    このエンドポイントがある理由:
        一覧と名刺の詳細は文字起こしを含まない（応答が大きくなるため）。
        「全文を見る」を押したときだけ、ここから取得する。

    パスに card_id を含めない理由:
        会話記録の id は全体で一意なので要らない。
        持ち主の確認は、crud 側で cards と JOIN して行う（CONV-13）。
    """
    conversation = crud_conversation.get_conversation(db, conversation_id, owner_id=user.id)
    if conversation is None:
        raise _conversation_not_found(conversation_id)
    return ConversationRead.model_validate(conversation)


@router.patch("/conversations/{conversation_id}", responses=_CONVERSATION_NOT_FOUND)
def update_conversation(
    conversation_id: int,
    payload: ConversationUpdate,
    user: CurrentUser,
    db: DbSession,
) -> ConversationRead:
    """会話記録の一部を更新する。

    送った項目だけが変わる（PATCH の意味）。文字起こしや要約を
    後から埋める使い方を想定している。

    StaleDataError を 404 にする理由:
        取得してから UPDATE するまでの間に、他の人が同じ記録
        （または名刺）を削除した場合、UPDATE 文が 0 行に一致して
        SQLAlchemy が StaleDataError を投げる。
        そのままだと 500 になるが、利用者にとっては
        「無い記録を編集しようとした」なので 404 が正しい
        （名刺と同じ。docs/05-phase3-cards-crud.md 6.4）。
    """
    conversation = crud_conversation.get_conversation(db, conversation_id, owner_id=user.id)
    if conversation is None:
        raise _conversation_not_found(conversation_id)

    try:
        updated = crud_conversation.update_conversation(db, conversation, payload)
    except StaleDataError:
        db.rollback()
        raise _conversation_not_found(conversation_id) from None

    return ConversationRead.model_validate(updated)


@router.delete(
    "/conversations/{conversation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_CONVERSATION_NOT_FOUND,
)
def delete_conversation(conversation_id: int, user: CurrentUser, db: DbSession) -> None:
    """会話記録を削除する。

    204（本文なし）を返す理由と、確認した直後に行が消えていた場合の
    扱いは、名刺の削除と同じ（docs/05-phase3-cards-crud.md 6.1・6.4）。
    0 行に一致する DELETE で SQLAlchemy は例外を投げず警告を出すだけなので、
    その場合も 204 になる。
    """
    conversation = crud_conversation.get_conversation(db, conversation_id, owner_id=user.id)
    if conversation is None:
        raise _conversation_not_found(conversation_id)

    crud_conversation.delete_conversation(db, conversation)
