"""課題のグループの読み出し（docs/specs/clusters-api.md）。

書き込みはグループ分けのジョブ（app/workers/tasks/clusters.py）だけが行う。
ここは API から読むためのもの。
"""

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload, with_expression

# 名刺の一覧（GET /cards）と同じ並び順・同じ「最後に会った日時」を使うため、card.py の部品を借りる。
# 書き写すと、片方だけ直して一覧とグループで並びや日時が食い違うことがある
from app.crud.card import _card_list_order, _last_met_at_expression
from app.models.card import Card
from app.models.conversation import Conversation
from app.models.conversation_participant import ConversationParticipant
from app.models.pain_point import PainPoint
from app.models.pain_point_cluster import PainPointCluster


@dataclass(frozen=True)
class ClusterSummary:
    """一覧の 1 件。数は取得したときの所属から数える（CAPI-03）。"""

    id: int
    name: str
    card_count: int
    pain_point_count: int


@dataclass(frozen=True)
class ClusterPainPoint:
    id: int
    text: str
    conversation_id: int


@dataclass(frozen=True)
class ClusterMember:
    card: Card
    pain_points: list[ClusterPainPoint]


def list_clusters(db: Session, *, owner_id: int) -> list[ClusterSummary]:
    """自分のグループのうち、名刺が 2 枚以上のものを人数の多い順に返す（CAPI-05・CAPI-06）。

    1 回の問い合わせで数える理由（CAPI-07）:
        グループごとに数えると、グループの数だけ問い合わせが増える。
        課題 → 会話記録と結合して GROUP BY すれば、全部のグループの数が一度に出る。

    数を保存せず、毎回数える理由（CAPI-03）:
        名刺や会話記録を消すと、課題の行ごと消える（ON DELETE CASCADE）。
        数を保存していると、作り直しのジョブが動くまで消えた人が数に残る。
    """
    # 参加者ごとに 1 枚と数える（PART-44）。複数人の会話から出た課題は、
    # 参加していた名刺の枚数ぶん「その課題を話した相手」がいることになる
    card_count = func.count(func.distinct(ConversationParticipant.card_id))
    rows = db.execute(
        select(
            PainPointCluster.id,
            PainPointCluster.name,
            card_count.label("card_count"),
            func.count(PainPoint.id).label("pain_point_count"),
        )
        .join(PainPoint, PainPoint.cluster_id == PainPointCluster.id)
        .join(Conversation, Conversation.id == PainPoint.conversation_id)
        .join(
            ConversationParticipant,
            ConversationParticipant.conversation_id == Conversation.id,
        )
        .where(PainPointCluster.owner_id == owner_id)
        .group_by(PainPointCluster.id)
        # 1 枚以下になったものは「似た相手のグループ」ではないので、作り直しまで出さない
        .having(card_count >= 2)
        .order_by(card_count.desc(), PainPointCluster.id)
    ).all()
    return [
        ClusterSummary(
            id=row.id,
            name=row.name,
            card_count=row.card_count,
            pain_point_count=row.pain_point_count,
        )
        for row in rows
    ]


def get_cluster(db: Session, cluster_id: int, *, owner_id: int) -> PainPointCluster | None:
    """自分のグループを 1 つ返す。無い・他人のものなら None（CAPI-02）。"""
    return db.scalars(
        select(PainPointCluster).where(
            PainPointCluster.id == cluster_id, PainPointCluster.owner_id == owner_id
        )
    ).one_or_none()


def list_cluster_members(db: Session, cluster: PainPointCluster) -> list[ClusterMember]:
    """グループに入っている名刺と、その名刺のうちこのグループに入っている課題を返す（CAPI-08）。

    2 回に分けて読む理由（CAPI-12）:
        1 回目で課題（とその名刺の ID）を、2 回目で名刺をまとめて読む。
        名刺の読み方は一覧（GET /cards）と同じにして、CardRead をそのまま返せるようにする
        （最後に会った日時とタグ。意味検索と同じ）。どちらも件数によらず 1 回で済む。

    課題の並び（CAPI-09）:
        会話記録の新しい順。名刺の詳細で会話記録を並べる順（met_at の降順、同じなら id の降順）と
        そろえ、最近聞いた課題が先に来るようにする。同じ会話記録の中では抜き出した順（position）。
    """
    pain_points = db.execute(
        select(
            PainPoint.id,
            PainPoint.text,
            PainPoint.conversation_id,
            ConversationParticipant.card_id,
        )
        .join(Conversation, Conversation.id == PainPoint.conversation_id)
        .join(
            ConversationParticipant,
            ConversationParticipant.conversation_id == Conversation.id,
        )
        .where(PainPoint.cluster_id == cluster.id)
        .order_by(Conversation.met_at.desc(), Conversation.id.desc(), PainPoint.position)
    ).all()
    if not pain_points:
        return []

    by_card: dict[int, list[ClusterPainPoint]] = {}
    for row in pain_points:
        by_card.setdefault(row.card_id, []).append(
            ClusterPainPoint(id=row.id, text=row.text, conversation_id=row.conversation_id)
        )

    last_met_at = _last_met_at_expression()
    cards = db.scalars(
        select(Card)
        # 持ち主でも絞る。グループと課題の持ち主は同じはずだが、
        # 万一ずれていても他人の名刺を返さないようにする
        .where(Card.id.in_(by_card), Card.owner_id == cluster.owner_id)
        .options(with_expression(Card.last_met_at, last_met_at), selectinload(Card.tag_links))
        .order_by(*_card_list_order(last_met_at))
    ).all()
    return [ClusterMember(card=card, pain_points=by_card[card.id]) for card in cards]
