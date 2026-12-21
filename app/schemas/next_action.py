"""次のアクション（next_actions）の API 入出力スキーマ（docs/specs/next-actions.md 第 3 章）。

NextActionCreate        登録の入力。どの会話に付けるかは URL が決める
NextActionUpdate        編集の入力。送った項目だけを変える
NextActionRead          出力
NextActionListItemRead  会話をまたいだ一覧の 1 件。元の会話の手がかりを足したもの
"""

from datetime import date, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from app.models.next_action import CONTENT_MAX_LENGTH

_CONTENT_DESCRIPTION = "内容（前後の空白を除いて 1〜200 文字）"
_DUE_DATE_DESCRIPTION = "期限（日付だけ。YYYY-MM-DD）。null は期限なし"


class NextActionStatus(StrEnum):
    """GET /next-actions の status（NACT-09）。"""

    OPEN = "open"
    COMPLETED = "completed"


class NextActionCreate(BaseModel):
    """POST /conversations/{conversation_id}/next-actions で受け取る入力。

    conversation_id を含めない理由:
        どの会話に付けるかは URL が決める。本文でも指定できると、
        他人の会話の id を書いて付けられてしまう（Mass Assignment。docs/09-authorization.md §5）。
    extra="forbid" で、知らない項目（owner_id など）は 422 にする。
    """

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    content: str = Field(
        min_length=1,
        max_length=CONTENT_MAX_LENGTH,
        description=_CONTENT_DESCRIPTION,
        examples=["金曜までに資料を送る"],
    )
    due_date: date | None = Field(
        default=None, description=_DUE_DATE_DESCRIPTION, examples=["2026-12-25"]
    )


class NextActionUpdate(BaseModel):
    """PATCH /next-actions/{next_action_id} で受け取る入力（NACT-12・NACT-13）。

    省略と null を分ける理由:
        due_date の null は「期限を外す」という意味のある操作。省略は「変えない」。
        crud は model_fields_set（送られた項目）を見て、送られたものだけを変える。

    content・completed の null を 422 にする理由:
        内容の無いアクションや、完了かどうか分からないアクションは作れない。
        null を「変えない」と読むと、送った側の誤り（値の入れ忘れ）に気付けない。
        field_validator は既定値（省略）では動かないので、明示した null だけを弾ける。
    """

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    content: str | None = Field(
        default=None,
        min_length=1,
        max_length=CONTENT_MAX_LENGTH,
        description=_CONTENT_DESCRIPTION,
    )
    due_date: date | None = Field(default=None, description=_DUE_DATE_DESCRIPTION)
    # StrictBool: "yes"・"true"・1 を true と読まない。完了は取り消しのきかない見た目の変化なので、
    # 型の違う値は送り手の誤りとして 422 にする
    completed: StrictBool | None = Field(
        default=None,
        description="true で完了にする（もう完了していれば日時を変えない）。false で未完了に戻す",
    )

    @field_validator("content", "completed")
    @classmethod
    def _reject_null(cls, value: object) -> object:
        if value is None:
            raise ValueError("null は指定できません（変えないときは項目を省略してください）")
        return value


class NextActionRead(BaseModel):
    """次のアクションの出力（NACT-04）。completed は completed_at から求める。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    conversation_id: int
    content: str
    due_date: date | None
    completed: bool
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class NextActionConversationRead(BaseModel):
    """一覧の 1 件に付ける、元の会話の手がかり（NACT-09）。

    会話を丸ごと返さない理由:
        会話記録の出力には文字起こし（数万文字になりうる）や課題も入る。
        一覧で要るのは「いつ・どこで・誰と」の手がかりと、開くための ID だけ。
    """

    model_config = ConfigDict(from_attributes=True)

    id: int = Field(description="会話記録の ID（GET /conversations/{id} で開ける）")
    met_at: datetime
    event_name: str | None
    participant_card_ids: list[int] = Field(description="参加者の名刺 ID（昇順）")


class NextActionListItemRead(NextActionRead):
    """GET /next-actions の 1 件。"""

    conversation: NextActionConversationRead
