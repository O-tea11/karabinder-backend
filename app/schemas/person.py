"""人物（people）の API 出力スキーマ。仕様は docs/specs/people.md 第 4 章。"""

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.card import CardDetailRead


class PersonRead(BaseModel):
    """GET /people/{person_id} が返す人物 1 人の形（PSN-19）。

    氏名を持たない理由（PSN-05）:
        表示に使う氏名・会社・役職は名刺の側にある。人物にも持たせると
        どちらが正かを決められなくなる。画面は cards の先頭
        （いちばん新しい名刺）から読む。

    cards を CardDetailRead にしている理由（PSN-20）:
        この画面は「この人と何を話したか」を見るためのもの。
        会話記録を含まない形だと、名刺ごとに GET /cards/{id} を
        呼び直すことになる。
    """

    model_config = ConfigDict(from_attributes=True)

    id: int = Field(description="人物の ID（名刺の ID とは別の識別子）", examples=[101])

    # 既定値を付けない理由は CardRead.last_met_at・tags と同じ（PSN-23）:
    #   必ず 1 件以上入る（名刺 0 枚の人物は存在しない。PSN-06）。
    #   既定値を付けると OpenAPI の required から外れ、生成される型が
    #   cards?: CardDetailRead[] になってしまう。
    cards: list[CardDetailRead] = Field(
        description="この人物に属する名刺（撮影日時の降順。必ず 1 件以上）",
    )
