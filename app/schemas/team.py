"""チームと共有範囲の API 入出力スキーマ（docs/specs/team-sharing.md）。

TeamCreate / TeamRead / TeamMemberAdd / TeamMemberRead   チームの API（§3）
ConversationSharingUpdate / ConversationSharingRead      共有範囲の設定（§4）
TeamConversationRead / TeamConversationDetailRead        共有された会話（§5）
"""

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.models.team import TEAM_NAME_MAX_LENGTH
from app.schemas.tag import TagRead
from app.schemas.user import normalize_email


class ShareScope(StrEnum):
    """共有範囲（TEAM-03）。"""

    PRIVATE = "private"
    TEAM = "team"


class TeamRole(StrEnum):
    ADMIN = "admin"
    MEMBER = "member"


# ================================================================ チーム


class TeamCreate(BaseModel):
    """POST /teams の入力（TEAM-05）。"""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str = Field(
        min_length=1,
        max_length=TEAM_NAME_MAX_LENGTH,
        description="チーム名（前後の空白を除いて 1〜100 文字）",
        examples=["営業部"],
    )


class TeamMemberAdd(BaseModel):
    """POST /teams/me/members の入力（TEAM-08）。"""

    model_config = ConfigDict(extra="forbid")

    email: EmailStr = Field(description="加える人のメールアドレス（登録済みのユーザー）")

    @field_validator("email", mode="before")
    @classmethod
    def _normalize(cls, value: Any) -> Any:
        """ログインと同じく、前後の空白を除いて小文字にそろえる（app/schemas/user.py）。"""
        return normalize_email(value) if isinstance(value, str) else value


class TeamMemberRead(BaseModel):
    """チームのメンバー 1 人。"""

    model_config = ConfigDict(from_attributes=True)

    user_id: int
    email: str
    role: TeamRole
    joined_at: datetime

    @model_validator(mode="before")
    @classmethod
    def _from_membership(cls, value: Any) -> Any:
        """TeamMember（ORM）から、メールアドレスと加わった日時を取り出す。

        列の名前（created_at）と API の名前（joined_at）が違い、メールアドレスは
        users の側にあるので、from_attributes だけでは読めない。
        """
        if hasattr(value, "user") and hasattr(value, "role"):
            return {
                "user_id": value.user_id,
                "email": value.user.email,
                "role": value.role,
                "joined_at": value.created_at,
            }
        return value


class TeamRead(BaseModel):
    """GET /teams/me などで返すチーム。members は管理者が先、あとは加わった順。"""

    id: int
    name: str
    my_role: TeamRole = Field(description="ログイン中のユーザーの役割")
    members: list[TeamMemberRead]


# ================================================================ 共有範囲


class ConversationSharingUpdate(BaseModel):
    """PUT /conversations/{conversation_id}/sharing の入力（TEAM-13〜TEAM-16）。

    どちらも必須にする理由:
        PUT は「この状態にする」操作。片方だけを送れると、もう片方が今どうなっているかを
        送り手が知らないまま変わる（録音だけ共有されたままになる、など）。
    """

    model_config = ConfigDict(extra="forbid")

    share_scope: ShareScope = Field(description="会話の共有範囲")
    recording_share_scope: ShareScope = Field(
        description="録音（文字起こしを含む）の共有範囲。team にするには share_scope も team"
    )

    @model_validator(mode="after")
    def _recording_needs_conversation(self) -> "ConversationSharingUpdate":
        """会話を共有せずに録音だけを共有することはできない（TEAM-04・TEAM-14）。"""
        if self.recording_share_scope is ShareScope.TEAM and self.share_scope is ShareScope.PRIVATE:
            raise ValueError("録音を共有するには、会話も共有してください")
        return self


class ConversationSharingRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    share_scope: ShareScope
    recording_share_scope: ShareScope


# ================================================================ 共有された会話


class TeamConversationOwnerRead(BaseModel):
    user_id: int
    email: str


class TeamParticipantRead(BaseModel):
    """共有された会話の参加者（TEAM-24）。

    電話番号・メールアドレスなどを返さない理由:
        共有したのは「会話」で、名刺（連絡先）ではない。誰と何を話したかが
        分かれば足り、連絡先まで社内に広げる必要はない。
    """

    model_config = ConfigDict(from_attributes=True)

    name: str
    company: str | None
    department: str | None
    job_title: str | None


class TeamRecordingRead(BaseModel):
    id: int
    position: int
    audio_url: str = Field(description="チーム用の取得 API の相対パス（TEAM-22）")


class TeamConversationRead(BaseModel):
    """GET /team/conversations の 1 件（TEAM-21〜TEAM-24）。"""

    id: int
    owner: TeamConversationOwnerRead
    met_at: datetime
    event_name: str | None
    note: str | None
    summary: str | None
    pain_points: list[str]
    tags: list[TagRead]
    participants: list[TeamParticipantRead]
    recording_shared: bool = Field(description="録音（と文字起こし）も共有されているか")
    recordings: list[TeamRecordingRead] = Field(
        description="録音（位置の昇順）。録音が共有されていなければ空の配列"
    )
    audio_url: str | None = Field(
        description="旧方式の単一録音のチーム用 URL。録音が共有されていない・無ければ null"
    )


class TeamConversationDetailRead(TeamConversationRead):
    """GET /team/conversations/{conversation_id}。文字起こしを足したもの。"""

    transcript: str | None = Field(
        description="文字起こしの全文。録音が共有されていなければ null（TEAM-21）"
    )
