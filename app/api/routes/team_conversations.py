"""会話の共有範囲の設定と、チームに共有された会話を読むエンドポイント
（docs/specs/team-sharing.md 第 4・5 章）。

本人用の /conversations/... と別のパス（/team/conversations/...）にしている理由（TEAM-20）:
    本人用の API はどれも「持ち主でなければ 404」を前提に作られている
    （get_owned_conversation）。そこにチームの条件を足すと、編集・削除・録音の送信まで
    チームのメンバーに開くかを 1 本ずつ考え直すことになり、考え漏れがそのまま漏洩になる。
    読むだけの API を別に置けば、本人用の API は 1 行も変えずに済む。
"""

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Response, status

from app.api.deps import CurrentUser, OwnedConversation, StorageSettings
from app.core import storage
from app.crud import team as crud_team
from app.db.session import DbSession
from app.models.conversation import Conversation
from app.schemas.tag import TagRead
from app.schemas.team import (
    ConversationSharingRead,
    ConversationSharingUpdate,
    ShareScope,
    TeamConversationDetailRead,
    TeamConversationOwnerRead,
    TeamConversationRead,
    TeamParticipantRead,
    TeamRecordingRead,
)

router = APIRouter(tags=["team-sharing"])

_CONVERSATION_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "会話記録が無い、共有されていない、または別のチームの会話記録",
    },
}
_AUDIO_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_200_OK: {
        "content": {"audio/mp4": {}, "audio/mpeg": {}, "audio/wav": {}},
        "description": "録音のバイト列",
    },
    status.HTTP_404_NOT_FOUND: {
        "description": "会話記録が読めない、録音が共有されていない、または録音が無い",
    },
    status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "録音の保存先に接続できない"},
}


# ================================================================ 共有範囲の設定


@router.get(
    "/conversations/{conversation_id}/sharing",
    responses={status.HTTP_404_NOT_FOUND: {"description": "会話記録が無い・他のユーザーのもの"}},
)
def get_sharing(conversation: OwnedConversation) -> ConversationSharingRead:
    """会話の共有範囲を返す（TEAM-13）。持ち主だけが使える。"""
    return ConversationSharingRead.model_validate(conversation)


@router.put(
    "/conversations/{conversation_id}/sharing",
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "会話記録が無い・他のユーザーのもの"},
        status.HTTP_409_CONFLICT: {"description": "チームに入っていないのに team にしようとした"},
    },
)
def put_sharing(
    conversation: OwnedConversation,
    payload: ConversationSharingUpdate,
    user: CurrentUser,
    db: DbSession,
) -> ConversationSharingRead:
    """会話と録音の共有範囲を変える（TEAM-14〜TEAM-16）。

    チームに入っていないのに team を選べない理由（TEAM-15）:
        受け付けてしまうと、あとでチームに入った瞬間に、その会話が自動で共有される。
        本人が「今のチームに見せる」と決めたときだけ共有されるようにする。
    """
    wants_team = ShareScope.TEAM in (payload.share_scope, payload.recording_share_scope)
    if wants_team and crud_team.get_membership(db, user.id) is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="チームに入っていません")
    updated = crud_team.set_sharing(db, conversation, payload)
    return ConversationSharingRead.model_validate(updated)


# ================================================================ 共有された会話を読む


def _viewer_team_id(db: DbSession, user_id: int) -> int:
    membership = crud_team.get_membership(db, user_id)
    if membership is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="チームに入っていません")
    return membership.team_id


def _not_found(conversation_id: int) -> HTTPException:
    """読めない会話の 404（TEAM-19）。無い・共有されていない・別のチームを区別しない。

    本人用の 404（CONV-13）と同じ本文にする理由:
        「共有されていない」と伝えると、その ID の会話があることが分かってしまう。
    """
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"会話記録が見つかりません (id={conversation_id})",
    )


def _readable(db: DbSession, conversation_id: int, user_id: int) -> tuple[Conversation, str]:
    """読める会話と持ち主のメールアドレスを返す。読めなければ 404。

    チームに入っていないときも、一覧と違って「会話が見つからない」にする:
        ID を指定した取得なので、本人用の API と同じく「その会話は無い」と答える。
    """
    membership = crud_team.get_membership(db, user_id)
    found = (
        None
        if membership is None
        else crud_team.get_shared_conversation(
            db, conversation_id, viewer_team_id=membership.team_id
        )
    )
    if found is None:
        raise _not_found(conversation_id)
    return found


def _view(conversation: Conversation, owner_email: str) -> dict[str, Any]:
    """共有された会話を、チーム用の形にする（TEAM-21〜TEAM-24）。

    録音を共有していないときに、録音の項目を空にする場所をここ 1 か所にする:
        一覧・1 件の両方がここを通るので、片方だけ文字起こしが漏れることがない。
    """
    recording_shared = conversation.recording_share_scope == ShareScope.TEAM.value
    base = f"/team/conversations/{conversation.id}"
    return {
        "id": conversation.id,
        "owner": TeamConversationOwnerRead(user_id=conversation.owner_id, email=owner_email),
        "met_at": conversation.met_at,
        "event_name": conversation.event_name,
        "note": conversation.note,
        "summary": conversation.summary,
        "pain_points": [pain_point.text for pain_point in conversation.pain_points],
        "tags": [TagRead.model_validate(tag) for tag in conversation.tags],
        "participants": [TeamParticipantRead.model_validate(c) for c in conversation.participants],
        "recording_shared": recording_shared,
        "recordings": (
            [
                TeamRecordingRead(
                    id=r.id, position=r.position, audio_url=f"{base}/recordings/{r.id}"
                )
                for r in conversation.recordings
            ]
            if recording_shared
            else []
        ),
        # 旧方式（単一の録音）だけが会話直下の URL を持つ（本人用の audio_url と同じ決め。REC-38）
        "audio_url": (
            f"{base}/audio"
            if recording_shared
            and conversation.recording_count == 0
            and conversation.audio_key is not None
            else None
        ),
        "transcript": conversation.transcript if recording_shared else None,
    }


@router.get(
    "/team/conversations",
    responses={status.HTTP_404_NOT_FOUND: {"description": "チームに入っていない"}},
)
def list_team_conversations(
    user: CurrentUser,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100, description="取得する件数の上限（1〜100）")] = 50,
    offset: Annotated[int, Query(ge=0, description="読み飛ばす件数")] = 0,
) -> list[TeamConversationRead]:
    """チームに共有された会話を、会った日時の新しい順で返す（TEAM-17・TEAM-18）。

    自分が共有した会話も含める理由:
        「チームから何が見えているか」を、共有した本人も同じ画面で確かめられるようにする。
    """
    team_id = _viewer_team_id(db, user.id)
    rows = crud_team.list_shared_conversations(
        db, viewer_team_id=team_id, limit=limit, offset=offset
    )
    return [TeamConversationRead.model_validate(_view(c, email)) for c, email in rows]


@router.get("/team/conversations/{conversation_id}", responses=_CONVERSATION_NOT_FOUND)
def get_team_conversation(
    conversation_id: int, user: CurrentUser, db: DbSession
) -> TeamConversationDetailRead:
    """チームに共有された会話を 1 件返す（TEAM-19・TEAM-21）。"""
    conversation, email = _readable(db, conversation_id, user.id)
    return TeamConversationDetailRead.model_validate(_view(conversation, email))


def _audio_response(data: bytes, content_type: str) -> Response:
    """録音を返す。ヘッダーは本人用と同じ（AUD-12。第三者の声を含むので共有キャッシュに置かせない）。"""
    return Response(
        content=data,
        media_type=content_type,
        headers={"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff"},
    )


def _no_audio() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="録音がありません")


def _read_object(key: str, settings: StorageSettings) -> storage.StoredObject:
    try:
        return storage.get_object(key, settings=settings)
    except storage.ObjectNotFoundError:
        raise _no_audio() from None
    except storage.CONNECTION_ERRORS:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="録音の保存先に接続できません",
        ) from None


@router.get(
    "/team/conversations/{conversation_id}/audio",
    response_class=Response,
    responses=_AUDIO_RESPONSES,
)
def get_team_conversation_audio(
    conversation_id: int, user: CurrentUser, db: DbSession, storage_settings: StorageSettings
) -> Response:
    """共有された会話の録音（旧方式の単一録音）を返す（TEAM-23）。

    会話が読めても、録音が共有されていなければ 404 にする:
        Issue #74 の完了条件「会話だけを共有した場合、音声の URL を直接指定しても
        録音を取得できない」をサーバーで守る。URL を知っているかどうかに頼らない。
    """
    conversation, _email = _readable(db, conversation_id, user.id)
    if (
        conversation.recording_share_scope != ShareScope.TEAM.value
        or conversation.audio_key is None
    ):
        raise _no_audio()
    stored = _read_object(conversation.audio_key, storage_settings)
    return _audio_response(stored.data, stored.content_type)


@router.get(
    "/team/conversations/{conversation_id}/recordings/{recording_id}",
    response_class=Response,
    responses=_AUDIO_RESPONSES,
)
def get_team_recording_audio(
    conversation_id: int,
    recording_id: int,
    user: CurrentUser,
    db: DbSession,
    storage_settings: StorageSettings,
) -> Response:
    """共有された会話の録音 1 本を返す（TEAM-23）。"""
    conversation, _email = _readable(db, conversation_id, user.id)
    recording = crud_team.get_shared_recording(db, conversation, recording_id)
    if recording is None:
        raise _no_audio()
    stored = _read_object(recording.audio_key, storage_settings)
    return _audio_response(stored.data, recording.content_type)
