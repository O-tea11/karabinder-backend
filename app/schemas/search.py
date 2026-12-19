"""意味検索（GET /search）の出力（docs/specs/search.md §3.4）。

名刺を CardRead のまま入れる理由:
    一覧（GET /cards）と同じ形にしておくと、フロントは名刺の表示部品をそのまま使える。
    検索で増えるのは「どれくらい近いか」と「何が近かったか」だけなので、それを横に添える。
"""

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.card import CardRead


class SearchMatchRead(BaseModel):
    """名刺の中で、検索語にいちばん近かった要約または課題（SRCH-08）。

    これを返す理由:
        近さの数字だけでは、なぜその人が出てきたのか分からない。
        「この課題が近かった」と見せれば、利用者が結果を信じてよいか判断できる。
    """

    kind: Literal["summary", "pain_point"] = Field(
        description="いちばん近かったものの種類（要約か課題か）", examples=["pain_point"]
    )
    text: str = Field(description="要約の全文、または課題の文", examples=["在庫管理が手作業"])
    conversation_id: int = Field(description="それが付いた会話記録の ID", examples=[1])


class CardSearchResultRead(BaseModel):
    """意味検索の結果の 1 件。"""

    card: CardRead
    similarity: float = Field(
        description="検索語との近さ（コサイン類似度。-1〜1、大きいほど近い）", examples=[0.78]
    )
    match: SearchMatchRead
