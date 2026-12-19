"""課題が似ている相手のグループ（pain_point_clusters テーブル）のモデル定義（#32）。

仕様は docs/specs/clusters.md §3、理由は docs/23-pain-point-clusters.md。

このテーブルが表すもの:
    1 人のユーザーの課題のうち、似たものを集めたまとまり 1 つと、その名前
    （例: 「在庫管理の手間」）。どの課題が入っているかは、課題の側（pain_points.cluster_id）に持つ。

所属を課題の側に持つ理由（CLU-02）:
    1 枚の名刺には、別々の話の課題が並ぶことがある（在庫の話と採用の話など）。
    名刺ごとに 1 つのグループにすると、どちらかの話が消える。課題ごとなら両方に入れる。

書くのはグループ分けのジョブ（app/workers/tasks/clusters.py）だけ:
    作り直すたびに、そのユーザーの行を全部消して書き直す（CLU-13）。
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.clustering import MAX_CLUSTER_NAME_CHARS
from app.db.base import Base


class PainPointCluster(Base):
    """似た課題のまとまり 1 つ。"""

    __tablename__ = "pain_point_clusters"

    id: Mapped[int] = mapped_column(primary_key=True)

    # 誰のグループか（CLU-03）。
    #
    # ondelete="CASCADE": ユーザーを消すとグループも DB が消す（名刺と同じ）。
    # index=True: 作り直し・一覧（#33）とも、毎回この列で絞り込むため
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)

    # グループ名（CLU-08〜CLU-10）。整える処理で MAX_CLUSTER_NAME_CHARS（30 文字）に切ってから入れる
    name: Mapped[str] = mapped_column(String(MAX_CLUSTER_NAME_CHARS))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        """デバッグ時に中身が分かる表示にする（名前は課題の言い換えなので出さない）。"""
        return f"<PainPointCluster id={self.id} owner_id={self.owner_id}>"
