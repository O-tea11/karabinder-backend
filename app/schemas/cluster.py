"""課題のグループの API の形（docs/specs/clusters-api.md）。"""

from pydantic import BaseModel

from app.schemas.card import CardRead


class ClusterRead(BaseModel):
    """グループ 1 つ（GET /clusters の 1 件。CAPI-04）。

    人数（card_count）を返す理由:
        一覧で「何人が同じことで困っているか」が、グループを開く前に分かるようにする。
        課題の件数（pain_point_count）とは別に数える（1 人から 2 件聞いても 1 人）。
    """

    id: int
    name: str
    card_count: int
    pain_point_count: int


class ClusterPainPointRead(BaseModel):
    """グループに入っている課題 1 件（CAPI-08）。ベクトルは返さない（CAPI-11）。"""

    id: int
    text: str
    conversation_id: int


class ClusterCardRead(BaseModel):
    """グループに入っている名刺 1 枚と、その名刺のどの課題が入っているか（CAPI-08）。

    課題を一緒に返す理由:
        名刺だけでは、その人がなぜこのグループにいるのか分からない
        （名刺には別の話の課題も付いている）。意味検索の match と同じ考え方。
    """

    card: CardRead
    pain_points: list[ClusterPainPointRead]
