"""お礼メールの下書き（#34）の API 入出力スキーマ（docs/specs/draft-message.md §3）。

    DraftMessageCreate  POST /conversations/{id}/draft-message の入力
    DraftMessageRead    出力（件名と本文）

Create という名前にしている理由:
    保存はしない（MSG-03）が、POST の入力であることを示す名前を
    他のスキーマ（XxxCreate）と揃える。
"""

from pydantic import BaseModel, ConfigDict, Field

from app.core.draft_message import DraftPurpose


class DraftMessageCreate(BaseModel):
    """文面を作るときの入力。"""

    purpose: DraftPurpose = Field(
        default=DraftPurpose.THANKS,
        description=(
            "文面の目的。thanks はお礼、meeting は打ち合わせの依頼、material は資料の送付"
        ),
        examples=["thanks"],
    )


class DraftMessageRead(BaseModel):
    """API が返す文面（MSG-06）。

    from_attributes=True にしている理由:
        app/core/draft_message.py の DraftMessage（dataclass）から
        そのまま作れるようにするため。
    """

    model_config = ConfigDict(from_attributes=True)

    subject: str = Field(description="件名", examples=["先日はありがとうございました"])
    body: str = Field(
        description="本文（改行を含む）。署名は入らないので、送る前に自分で足す",
        examples=["山田様\n\n先日はお時間をいただきありがとうございました。"],
    )
