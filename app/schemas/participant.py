"""会話の参加者（conversation_participants）の API 入出力スキーマ。

仕様は docs/specs/conversation-participants.md 第 4 章。

    ParticipantsRead    GET /conversations/{id}/participants の出力
    ParticipantsUpdate  PUT /conversations/{id}/participants の入力
"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ParticipantsRead(BaseModel):
    """参加者の一覧（PART-21）。

    会話の全体（ConversationRead）ではなく、ID の配列だけを返す理由:
        この API はクライアントが「今の参加者」を確かめるために呼ぶ
        （PUT が届いたか分からないときの再確認。PART-22）。
        文字起こしや要約まで返すと、確かめるたびに大きな応答を送ることになる。

    conversation_id も返す理由:
        複数の会話の参加者を並行して確かめるとき、どの会話への応答かを
        本文だけで判断できるようにする。
    """

    conversation_id: int = Field(description="会話記録の ID", examples=[45])
    card_ids: list[int] = Field(
        description="参加している名刺の ID（昇順）。参加者がいなければ空の配列",
        examples=[[7, 15]],
    )


# 名刺 ID の配列。1 以上の整数で、同じ ID を 2 回含めない（PART-23）
_CardIds = Annotated[list[Annotated[int, Field(ge=1)]], Field(examples=[[7, 23]])]


class ParticipantsUpdate(BaseModel):
    """参加者をまとめて入れ替えるときの入力（PART-22〜PART-26）。

    追加・削除を別々の API にしない理由（PART-22）:
        「15 を外して 23 を足す」を 2 回に分けると、途中で通信が切れたときに
        片方だけが反映される。1 回の PUT で集合そのものを送れば、
        サーバー側で 1 つのトランザクションにできる。

    expected_card_ids を一緒に送らせる理由（PART-25）:
        2 台の端末で同じ会話を開いていると、片方が参加者を変えたあと、
        画面を更新していないもう片方が古い集合を前提に送ってくる。
        そのまま通すと先の変更が黙って消える。サーバーは現在の集合と
        突き合わせ、違っていれば 409 を返す（楽観的ロック。人物の
        expected_person_id と同じ考え方。docs/specs/people.md PSN-28）。

    extra="forbid" を付ける理由:
        既定では定義にない項目は黙って捨てられる。項目名を打ち間違えた
        リクエストが 200 で返り、「送ったのに変わらない」原因が分からなくなる。

    keep_unassigned を分けている理由（PART-26）:
        card_ids を空にする操作は「最後の 1 人を外す」ことで、
        押し間違いが起きやすい。確認した証としてこの項目を要求する。
        既定を false にしているので、知らずに空を送っても 422 で止まる。

    strict=True を付ける理由（#66 の CardPersonUpdate と揃える）:
        Pydantic は既定では文字列の "7" を数値の 7 として受け取る。
        それだと、項目の型を間違えたクライアントが 200 で通ってしまい、
        数字に見える文字列を送り続ける実装がそのまま残る。
        この本文は ID の配列と真偽値だけなので、型に厳しくしても
        利用者が困る入力が無い。
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    expected_card_ids: _CardIds = Field(
        description="クライアントが把握している現在の参加名刺 ID（順序は無視する）",
    )
    card_ids: _CardIds = Field(
        description="更新後の参加名刺 ID（順序は無視する）。空の配列は「参加者なしにする」",
    )
    keep_unassigned: bool = Field(
        default=False,
        description=(
            "card_ids を空にしてよいかの確認。空の配列を送るときに true でないと 422 を返す"
        ),
    )

    @field_validator("expected_card_ids", "card_ids")
    @classmethod
    def _reject_duplicates(cls, value: list[int]) -> list[int]:
        """同じ名刺 ID を 2 回含む配列を拒む（PART-23）。

        黙って重ねて扱わない理由:
            参加者は集合なので、重複は「送る側の作り間違い」を表している。
            受け取って 1 つにまとめると、画面の状態がずれていることに
            気づけないまま動き続ける。
        """
        if len(set(value)) != len(value):
            raise ValueError("同じ名刺 ID が 2 回以上含まれています")
        return value
