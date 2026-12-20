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

    # 宛先の名刺（#67。docs/specs/conversation-participants.md PART-39・PART-40）。
    #
    # 省略可にしている理由:
    #   参加者が 1 人の会話では選ぶ余地が無く、毎回送らせる意味がない。
    #   参加者が 2 人以上のときだけ必須とし、省略されたら route が 422 を返す
    #   （「参加者が何人か」は本文の検証では分からないため、Pydantic では表せない）。
    recipient_card_id: int | None = Field(
        default=None,
        ge=1,
        description=(
            "宛先にする参加者の名刺 ID。参加者が 2 人以上いる場合は必須。"
            "1 人のときは省略するとその名刺が宛先になる"
        ),
        examples=[23],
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
