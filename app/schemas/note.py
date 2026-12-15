"""メモ（notes）の API 入出力スキーマ。

会話記録（app/schemas/conversation.py）と同じ考え方で、用途ごとに分ける。

    NoteCreate  追加時の入力。card_id は URL から決まるので受け取らない
    NoteUpdate  編集時の入力
    NoteRead    出力
"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

# メモの本文の上限。
#
# DB の列は text（上限なし）だが、API では上限を設ける理由が 2 つある。
#   1. 名刺の詳細（GET /cards/{id}）にメモを含めるため、1 件が大きいと
#      応答が大きくなる（会話記録の transcript で起きた問題。
#      docs/10-phase4-conversations.md 3.1）
#   2. 手で書くメモとして 10,000 文字（およそ 5 ページ）を超えることは、
#      貼り付けの事故を疑う方が自然
#
# 「API の上限は DB の列と揃える」（CARD-02）の目的は、API は通るのに
# INSERT で落ちて原因の分からない 500 になるのを防ぐこと。
# API の方が厳しい側にあるぶんには、その問題は起きない。
BODY_MAX_LENGTH = 10_000


class NoteCreate(BaseModel):
    """POST /cards/{card_id}/notes で受け取る入力。

    card_id を含めない理由:
        どの名刺に付けるかは URL が決める。本文でも指定できると、
        他人の名刺の id を書いて書き込めてしまう
        （Mass Assignment。docs/09-authorization.md §5）。
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    # min_length=1 は「空のメモを作れない」指定。
    # str_strip_whitespace と組み合わせることで、空白だけの入力も弾ける。
    # 空のメモは一覧に空行が並ぶだけで、消す操作が増える
    body: str = Field(
        min_length=1,
        max_length=BODY_MAX_LENGTH,
        description="メモの本文",
        examples=["来月の展示会で再会予定"],
    )


class NoteUpdate(BaseModel):
    """PATCH /notes/{id} で受け取る入力。

    項目が body だけなので PUT でもよさそうに見えるが、PATCH にしている:
        将来メモに項目が増えたとき（タグ、色、固定表示など）、
        PUT だと「送らなかった項目が消える」挙動に変える必要が出る。
        最初から PATCH にしておけば、増えても呼び出し側の約束が変わらない。

    body の null を拒否する理由:
        列が NOT NULL なので、null を通すと UPDATE が失敗して 500 になる。
        「省略はできるが null は駄目」は型注釈では表せないため、
        field_validator で明示的に弾く（CardUpdate.name と同じ）。
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    body: str | None = Field(
        default=None,
        min_length=1,
        max_length=BODY_MAX_LENGTH,
        description="メモの本文。省略は可。null は不可（必須の項目なので消せない）",
        examples=["来月の展示会で再会予定"],
    )

    @field_validator("body")
    @classmethod
    def body_must_not_be_null(cls, value: str | None) -> str | None:
        """body に null が送られた場合を 422 にする。"""
        if value is None:
            raise ValueError("メモの本文は空にできません（項目ごと省略してください）")
        return value


class NoteRead(BaseModel):
    """API が返すメモの形。

    card_id を含める理由:
        編集・削除は /notes/{id} で呼ぶため、クライアントは
        「このメモがどの名刺のものか」を知る必要がある
        （会話記録と同じ。CONV-15）。
    """

    model_config = ConfigDict(from_attributes=True)

    id: int = Field(description="メモの ID（DB が自動で採番する）", examples=[1])
    card_id: int = Field(description="ひもづく名刺の ID", examples=[1])
    body: str = Field(description="メモの本文", examples=["来月の展示会で再会予定"])
    created_at: datetime = Field(description="登録日時（DB の時計で記録される）")
    updated_at: datetime = Field(description="最終更新日時")
