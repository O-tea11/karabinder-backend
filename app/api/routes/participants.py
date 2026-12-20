"""会話の参加者のエンドポイント。仕様は docs/specs/conversation-participants.md 第 4 章。

    GET  /conversations/{conversation_id}/participants  参加者の取得
    PUT  /conversations/{conversation_id}/participants  参加者の一括更新
    GET  /conversations?unassigned=true                 参加者がいない会話の一覧

未割当の一覧をこのファイルに置いている理由:
    「参加者がいない会話」は参加者の話なので、会話の API（conversations.py）ではなく
    こちらにまとめる。パスは /conversations だが、見ているのは参加関係。

ログイン必須:
    OwnedConversation（app/api/deps.py）と CurrentUser がトークンを検証する。
"""

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status

from app.api.deps import CurrentUser, OwnedConversation, card_not_found, conversation_not_found
from app.crud import participant as crud_participant
from app.crud.participant import (
    CardVanishedError,
    ConversationVanishedError,
    ParticipantsMismatchError,
)
from app.db.session import DbSession
from app.schemas.conversation import ConversationRead, ConversationSummaryRead
from app.schemas.participant import ParticipantsRead, ParticipantsUpdate

router = APIRouter(tags=["participants"])

_CONVERSATION_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "指定した id の会話記録が存在しない、または他のユーザーの会話記録",
    },
}

_UPDATE_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": (
            "会話記録か、card_ids のいずれかの名刺が存在しない"
            "（または他のユーザーのもの）。1 件も変更していない"
        ),
    },
    status.HTTP_409_CONFLICT: {
        "description": (
            "expected_card_ids が現在の参加者と違う（他の端末が先に変えた）。"
            "1 件も変更していないので、参加者を取得し直してからやり直す"
        ),
    },
}


@router.get("/conversations/{conversation_id}/participants", responses=_CONVERSATION_NOT_FOUND)
def get_participants(conversation: OwnedConversation, db: DbSession) -> ParticipantsRead:
    """会話に参加している名刺の ID を返す（PART-21）。

    conversation.participants（モデルの関係）ではなく crud を呼ぶ理由:
        関係をたどると Card の行をすべて読み込む。ここで要るのは ID だけなので、
        conversation_participants から ID の列だけを読む方が軽い。
    """
    return ParticipantsRead(
        conversation_id=conversation.id,
        card_ids=crud_participant.participant_card_ids(db, conversation.id),
    )


@router.put("/conversations/{conversation_id}/participants", responses=_UPDATE_RESPONSES)
def update_participants(
    conversation: OwnedConversation,
    payload: ParticipantsUpdate,
    user: CurrentUser,
    db: DbSession,
) -> ConversationRead:
    """会話の参加者を、送られた集合そのものに入れ替える（PART-22）。

    PUT にしている理由:
        送るのは「更新後の参加者すべて」で、一部を足し引きするのではない。
        同じ本文を 2 回送っても結果が変わらない（冪等）ので、PATCH より PUT が合う。

    更新後の会話（ConversationRead）を返す理由:
        画面は参加者を変えた直後に、その会話の表示を描き直す。
        participant_card_ids（PART-34）を含む最新の形を返せば、
        クライアントがもう一度取得しに来なくて済む。

    判定の順番（PART-27）:
        ① 会話が無い・他人の会話            → 404（OwnedConversation が投げる）
        ② 本文の形（重複・型）              → 422（Pydantic が投げる）
        ③ card_ids に他人・存在しない名刺   → 404（この関数で確かめる。
           確かめたあとに消された場合も、crud の CardVanishedError を 404 にする）
        ④ card_ids が空で未確認             → 422（この関数で確かめる）
        ⑤ expected_card_ids が現在と違う    → 409（crud が投げる）

        ③ を crud ではなく route で行う理由:
            「見つからない」を 404 に翻訳するのは route の仕事で、
            crud 層は HTTP を知らない（people.py と同じ）。
    """
    card_ids = set(payload.card_ids)
    if card_ids:
        owned = crud_participant.owned_card_ids(db, card_ids, owner_id=user.id)
        missing = sorted(card_ids - owned)
        if missing:
            # 最初の 1 枚を 404 の本文に入れる。全部を並べても、
            # 利用者が直せるのは「選び直す」ことだけなので、原因が 1 つ分かれば足りる
            raise card_not_found(missing[0])
    elif not payload.keep_unassigned:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="参加者を 0 人にするには keep_unassigned に true を指定してください",
        )

    try:
        updated = crud_participant.set_participants(
            db,
            conversation,
            expected_card_ids=set(payload.expected_card_ids),
            card_ids=card_ids,
        )
    except ConversationVanishedError as error:
        # 参加者を確かめたあとに、別の端末がその会話を消していた
        raise conversation_not_found(conversation.id) from error
    except CardVanishedError as error:
        # 持ち主を確かめたあとに、別の端末がその名刺を消していた（PART-24）。
        # どの名刺が消えたかは外部キー違反からは分からないので、
        # 巻き戻したあとにもう一度確かめて、無くなっている最初の 1 枚を返す
        vanished = sorted(
            card_ids - crud_participant.owned_card_ids(db, card_ids, owner_id=user.id)
        )
        raise card_not_found(vanished[0] if vanished else sorted(card_ids)[0]) from error
    except ParticipantsMismatchError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="会話の参加者が変更されています",
        ) from error

    return ConversationRead.model_validate(updated)


@router.get("/conversations")
def list_unassigned_conversations(
    user: CurrentUser,
    db: DbSession,
    unassigned: Annotated[
        bool,
        Query(
            description=(
                "true のみ受け付ける。参加者が 1 人もいない会話（未割当）を新しい順に返す"
            ),
        ),
    ] = False,
    limit: Annotated[
        int,
        Query(ge=1, le=100, description="1 回に返す件数（1〜100）"),
    ] = 50,
    offset: Annotated[
        int,
        Query(ge=0, description="先頭から読み飛ばす件数"),
    ] = 0,
) -> list[ConversationSummaryRead]:
    """参加者がいない会話の一覧を返す（PART-29）。

    unassigned=true だけを受け付ける理由（PART-30）:
        参加者がいる会話まで含む「全件の一覧」は件数に上限が無く、
        それを見せる画面も今は無い。必要になってから足す。
        省略や false を 200 の空配列にすると、「全件が 0 件」と誤解されるため
        422 で止める。

    この一覧が要る理由:
        相手の名刺を消すと、その会話は参加者が 0 人になる（PART-13）。
        名刺の下の一覧からは開けなくなるので、ここから開けるようにする。

    limit と offset を足した理由（#69。REC-28）:
        未割当の会話は、名刺を消すたびに増えうる。全部返すと応答の大きさに
        上限が無くなるので、名刺の一覧（CARD-20〜）と同じ形で区切る。
        範囲外（limit が 0 や 101、offset が負）は FastAPI が 422 にする。
    """
    if not unassigned:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="unassigned=true を指定してください",
        )
    conversations = crud_participant.list_unassigned_conversations(
        db, owner_id=user.id, limit=limit, offset=offset
    )
    return [ConversationSummaryRead.model_validate(c) for c in conversations]
