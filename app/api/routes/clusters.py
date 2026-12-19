"""課題のグループの取得（GET /clusters、GET /clusters/{id}/cards）。

仕様は docs/specs/clusters-api.md、理由は docs/24-pain-point-clusters.md §6。

読むだけにしている理由:
    グループは、課題のベクトルが保存されるたびにジョブが作り直す（docs/specs/clusters.md CLU-11）。
    API から作ったり直したりできると、次の作り直しで消えてしまう。
"""

from fastapi import APIRouter, HTTPException, status

from app.api.deps import CurrentUser
from app.crud import pain_point_cluster as crud_cluster
from app.db.session import DbSession
from app.schemas.card import CardRead
from app.schemas.cluster import ClusterCardRead, ClusterPainPointRead, ClusterRead

router = APIRouter(prefix="/clusters", tags=["clusters"])


def cluster_not_found() -> HTTPException:
    """「グループが見つからない」の 404（CAPI-02）。

    他人のグループでも、存在しないグループと同じ文面にする（名刺の 404 と同じ考え方）。
    違う文面にすると、ID を順に試すだけで「他人のグループがあるか」が分かってしまう。
    """
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="グループが見つかりません")


@router.get("")
def list_clusters(user: CurrentUser, db: DbSession) -> list[ClusterRead]:
    """自分のグループの一覧。名刺が 2 枚以上のものを、人数の多い順に返す（CAPI-04〜CAPI-06）。

    ページ分けをしない理由:
        グループは 1 人あたり多くても数十。一覧は全部見せたい（タグの一覧と同じ）。
    """
    return [
        ClusterRead(
            id=cluster.id,
            name=cluster.name,
            card_count=cluster.card_count,
            pain_point_count=cluster.pain_point_count,
        )
        for cluster in crud_cluster.list_clusters(db, owner_id=user.id)
    ]


@router.get(
    "/{cluster_id}/cards",
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "指定した id のグループが存在しない、または他のユーザーのグループ",
        },
    },
)
def list_cluster_cards(cluster_id: int, user: CurrentUser, db: DbSession) -> list[ClusterCardRead]:
    """グループに入っている名刺と、その名刺のどの課題が入っているかを返す（CAPI-08〜CAPI-10）。

    名刺が 1 枚以下になったグループでも 404 にしない理由（CAPI-10）:
        一覧からは消える（CAPI-05）が、自分のグループとしてはまだある。
        一覧を開いたあとで名刺を消した画面からでも、残りの名刺を見られるようにする。
    """
    cluster = crud_cluster.get_cluster(db, cluster_id, owner_id=user.id)
    if cluster is None:
        raise cluster_not_found()
    return [
        ClusterCardRead(
            card=CardRead.model_validate(member.card),
            pain_points=[
                ClusterPainPointRead(
                    id=pain_point.id,
                    text=pain_point.text,
                    conversation_id=pain_point.conversation_id,
                )
                for pain_point in member.pain_points
            ],
        )
        for member in crud_cluster.list_cluster_members(db, cluster)
    ]
