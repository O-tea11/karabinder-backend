"""ユーザーの課題をグループにまとめ直すジョブ（docs/specs/clusters.md §5）。

理由は docs/24-pain-point-clusters.md。

流れ:
    ベクトルのジョブが課題のベクトルを保存する
      → 名刺の持ち主の作り直しのジョブが積まれる（待っているものがあれば積まない）
      → このジョブが、その人の課題を全部まとめ直し、グループに名前を付けて保存する

手で試す・既にある課題でグループを作る:
    uv run python -m app.workers.tasks.clusters <ユーザーID>   → 1 人分を積む
    uv run python -m app.workers.tasks.clusters --all          → 課題のベクトルを持つ全員分を積む
    （worker が動いていること: uv run python -m app.workers）

課題が増えた分だけ足すのではなく、毎回全部まとめ直す理由（CLU-13）:
    階層クラスタリングは、1 件増えるだけでグループの境目が変わりうる
    （新しい課題が 2 つのグループの橋渡しになるなど）。足すだけにすると、
    作った順番でグループが変わり、同じデータから同じグループができなくなる（CLU-07）。
    1 人の課題は多くても数百件なので、全部まとめ直しても計算は数秒で終わる。
"""

import logging
import sys
from collections import Counter

from redis.exceptions import RedisError
from rq.job import Job, JobStatus
from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from app.core.clustering import (
    MAX_CLUSTER_NAME_CHARS,
    central_order,
    cluster_by_average_linkage,
    name_cluster,
)
from app.core.config import Settings, get_settings
from app.db.engine import SessionLocal
from app.models.card import Card
from app.models.conversation import Conversation
from app.models.conversation_participant import ConversationParticipant
from app.models.pain_point import PainPoint
from app.models.pain_point_cluster import PainPointCluster
from app.models.user import User
from app.workers.queue import JOB_RESULT_TTL_SECONDS, enqueue, fetch_job, get_redis

logger = logging.getLogger(__name__)

# ジョブの時間の上限（CLU-17）。
# グループ名の生成は、CPU では 1 つに 30 秒〜2 分半かかった（docs/24-pain-point-clusters.md §5）。
# グループが 10 を超えると、既定の 10 分では足りない
CLUSTER_JOB_TIMEOUT_SECONDS = 60 * 60

# グループ名を作るときに、モデルへ渡す課題の数の上限。
# 課題の多いグループでも、真ん中に近いものから 20 件あれば内容は分かる。
# 全部渡すと、読む量が増えて遅くなり、文脈の長さ（num_ctx）にも収まらなくなる
MAX_NAMING_SAMPLES = 20

# 1 回の作り直しで、モデルに作らせる名前の数の上限（CLU-20）。超えた分は真ん中の課題の文にする。
#
# 上限が無いと、グループの多い人（--all で初めて作る人など）の作り直しが時間の上限（60 分）を超え、
# 何も保存されないまま終わる。前の名前が無いので次も使い回せず、毎回同じところで止まる。
# 名前 1 つに最大 2 分半かかった（docs/24-pain-point-clusters.md §5）ので、10 個で 25 分ほど。
# グループは大きい順に並んでいるので、人数の多いグループから名前を作る
MAX_GENERATED_NAMES = 10

# 待っている作り直しのジョブ ID を覚えておく Redis のキー（CLU-12）
_PENDING_KEY = "karabinder:clusters:pending:{user_id}"


def cluster_pain_points(user_id: int) -> str:
    """ユーザーの課題をまとめ直し、グループと所属を保存する。

    戻り値:
        件数だけ（課題の本文もグループ名も Redis に残さない。JOB-11、CLU-16）。

    セッションを 2 回に分ける理由:
        名前の生成（Ollama の応答待ち）は 1 つに数十秒〜数分かかる。その間 DB の接続とロックを
        抱えたままにしないため（ほかのジョブと同じ）。そのぶん、保存の前に読み直して確かめる。

    Ollama に繋がらない場合（CLU-15）:
        OllamaError がそのまま外に出て、ジョブは失敗になる。名前の生成は保存の前に
        すべて済ませるので、そのときは前のグループがそのまま残る。
    """
    settings = get_settings()

    with SessionLocal() as db:
        if db.get(User, user_id) is None:
            logger.warning("ユーザーが見つかりません: id=%s", user_id)
            return "ユーザーが見つかりません"
        # id の順に読む。まとめ方は入力の順番で結果が決まるので、順番を固定する（CLU-07）
        rows = db.execute(
            select(
                PainPoint.id,
                PainPoint.text,
                PainPoint.embedding,
                PainPoint.cluster_id,
                # 参加者ごとに 1 行（PART-44）。複数人の会話の課題は、
                # 参加していた名刺それぞれの課題として数える
                ConversationParticipant.card_id,
            )
            .join(Conversation, Conversation.id == PainPoint.conversation_id)
            .join(
                ConversationParticipant,
                ConversationParticipant.conversation_id == Conversation.id,
            )
            .join(Card, Card.id == ConversationParticipant.card_id)
            .where(Card.owner_id == user_id, PainPoint.embedding.is_not(None))
            .order_by(PainPoint.id)
        ).all()
        old_names: dict[int, str] = {
            cluster_id: name
            for cluster_id, name in db.execute(
                select(PainPointCluster.id, PainPointCluster.name).where(
                    PainPointCluster.owner_id == user_id
                )
            ).all()
        }

    vectors = [list(row.embedding) for row in rows]
    groups = [
        group
        for group in cluster_by_average_linkage(
            vectors, min_similarity=settings.cluster_min_similarity
        )
        # 2 枚以上の名刺にまたがるものだけ（CLU-06）
        if len({rows[index].card_id for index in group}) >= 2
    ]

    # 名前は保存の前に全部決める（途中で Ollama が止まったら、何も書かずに失敗させる）
    named: list[tuple[str, list[int]]] = []
    reused: set[int] = set()
    generated = 0
    for group in groups:
        name = _reusable_name(
            [rows[index].cluster_id for index in group], old_names, already_used=reused
        )
        if name is None:
            order = [group[position] for position in central_order([vectors[i] for i in group])]
            if generated < MAX_GENERATED_NAMES:
                # 同じ文の課題（別の相手から同じ困りごとを聞いた）は 1 回だけ渡す
                samples = list(dict.fromkeys(rows[index].text for index in order))
                name = name_cluster(samples[:MAX_NAMING_SAMPLES], settings=settings)
                generated += 1
            # 使える名前が出なければ、真ん中の課題の文を名前にする（CLU-10）
            name = name or rows[order[0]].text[:MAX_CLUSTER_NAME_CHARS]
        named.append((name, [rows[index].id for index in group]))

    with SessionLocal() as db:
        # ユーザーの行をロックしてから書く（CLU-13）。同じユーザーの作り直しが同時に動くと、
        # 互いの消した・書いたグループが混ざる。後から来た方は、先の方が書き終えるまで待つ。
        #
        # key_share=True（FOR NO KEY UPDATE）にする理由:
        #   名刺やグループの行を作るとき、外部キーの確かめで users の行に FOR KEY SHARE が
        #   かかる。FOR UPDATE はそれとぶつかり、作り直しの間は名刺を作れなくなる
        user = db.execute(
            select(User.id).where(User.id == user_id).with_for_update(key_share=True)
        ).scalar_one_or_none()
        if user is None:
            logger.warning("グループ分けの間にユーザーが削除されました: id=%s", user_id)
            return "ユーザーが削除されました"

        # 読んだあとに、ほかの作り直しがグループを保存していたら、書き込まずに終える（CLU-13）。
        #
        # worker が 2 つ以上あると、名前を作っている間に、あとから積まれた作り直しが
        # 別の worker で先に終わることがある。あとから積まれた方は、こちらより新しい課題を読んでいる
        # （こちらが動き出したあとに積まれたもの。CLU-12）。上書きすると、その課題が抜け落ちる。
        # グループの行は作り直すたびに全部入れ替わるので、ID の集まりが変わったかで見分けられる
        current_ids = set(
            db.scalars(
                select(PainPointCluster.id).where(PainPointCluster.owner_id == user_id)
            ).all()
        )
        if current_ids != set(old_names):
            logger.info("ほかの作り直しが先に保存したため、保存しません: user_id=%s", user_id)
            return "ほかの作り直しが先に保存したため、保存しませんでした"

        # 書き換える課題の行を、id の順にロックしてから読み直す。
        # 新しいグループに入れる課題に加えて、前のグループに入っていた課題も含める
        # （前のグループを消すと、DB がそれらの cluster_id を NULL に書き換えるため）。
        # id の順にロックするのは、待ち合いを起こしにくくするため。ただし課題の抽出や名刺の削除は
        # 別の順で行を消すので、まれにデッドロックになりうる。そのときは PostgreSQL が片方を
        # 失敗させ、このジョブが失敗しても、次に課題のベクトルが保存されたときに作り直される
        member_ids = [pain_point_id for _, ids in named for pain_point_id in ids]
        alive = dict(
            db.execute(
                select(PainPoint.id, ConversationParticipant.card_id)
                .join(Conversation, Conversation.id == PainPoint.conversation_id)
                .join(
                    ConversationParticipant,
                    ConversationParticipant.conversation_id == Conversation.id,
                )
                .where(
                    or_(
                        PainPoint.id.in_(member_ids),
                        PainPoint.cluster_id.in_(list(old_names)),
                    )
                )
                .order_by(PainPoint.id)
                .with_for_update(of=PainPoint)
            ).all()
        )

        db.execute(delete(PainPointCluster).where(PainPointCluster.owner_id == user_id))
        saved_groups = 0
        saved_members = 0
        for name, ids in named:
            # 読んだあとに消えた課題には書き込まない。残りが 1 枚の名刺だけになったら保存しない
            remaining = [pain_point_id for pain_point_id in ids if pain_point_id in alive]
            if len({alive[pain_point_id] for pain_point_id in remaining}) < 2:
                continue
            cluster = PainPointCluster(owner_id=user_id, name=name)
            db.add(cluster)
            db.flush()
            db.execute(
                update(PainPoint).where(PainPoint.id.in_(remaining)).values(cluster_id=cluster.id)
            )
            saved_groups += 1
            saved_members += len(remaining)
        db.commit()

    logger.info(
        "グループを保存しました: user_id=%s / グループ %d 件・課題 %d 件",
        user_id,
        saved_groups,
        saved_members,
    )
    return f"グループ {saved_groups} 件・課題 {saved_members} 件"


def _reusable_name(
    old_cluster_ids: list[int | None], old_names: dict[int, str], *, already_used: set[int]
) -> str | None:
    """前のグループの名前を使い回せるなら、その名前を返す（CLU-08）。

    新しいグループの課題の半分以上が、前の 1 つのグループに入っていたら、同じグループとみなす。
    1 つの前のグループの名前は、1 つの新しいグループにだけ使う
    （前のグループが 2 つに分かれたとき、両方が同じ名前にならないように。先に出た大きい方が使う）。
    """
    counts = Counter(cluster_id for cluster_id in old_cluster_ids if cluster_id in old_names)
    if not counts:
        return None
    # 数が同じなら ID の小さい方（結果を毎回同じにする）
    cluster_id, count = min(counts.items(), key=lambda item: (-item[1], item[0]))
    if count * 2 < len(old_cluster_ids) or cluster_id in already_used:
        return None
    already_used.add(cluster_id)
    return old_names[cluster_id]


def enqueue_cluster_rebuild(user_id: int, *, settings: Settings | None = None) -> Job | None:
    """ユーザーの作り直しのジョブを積む。まだ始まらずに待っているものがあれば積まない（CLU-12）。

    戻り値:
        積んだジョブ。積まなかったときは None。

    「待っている」間だけ積まない理由:
        課題の抽出は会話記録ごとに続けて終わることがあり、そのたびに積むと、
        同じ作り直し（1 回に数分）が何度も並ぶ。待っているジョブは、動き出したときに
        その時点の課題を全部読むので、1 つあれば足りる。
        動き出したあとに増えた課題は読まれないので、そのときは新しく積む。

    待っているジョブは、ジョブ ID を Redis のキーに覚えておいて見分ける
    （RQ には「このユーザーの、このジョブが待っているか」を引く仕組みが無いため）。
    2 つの処理が同時に積むと 2 つ並ぶことがあるが、作り直しが 1 回増えるだけで結果は同じ。

    Redis に接続できないときは RedisError をそのまま送出する（呼ぶ側が扱いを決める）。
    """
    redis = get_redis(settings)
    key = _PENDING_KEY.format(user_id=user_id)
    pending_id = redis.get(key)
    if isinstance(pending_id, bytes):
        pending = fetch_job(pending_id.decode(), connection=redis)
        if pending is not None and pending.get_status() == JobStatus.QUEUED:
            return None
    job = enqueue(
        cluster_pain_points,
        user_id,
        user_id=user_id,
        timeout=CLUSTER_JOB_TIMEOUT_SECONDS,
        settings=settings,
    )
    # キーにも期限を付ける（ジョブの結果と同じ 1 日）。古いキーが残っても、
    # 指すジョブが待っていなければ積むので、期限は Redis を掃除するためだけのもの
    redis.set(key, job.id, ex=JOB_RESULT_TTL_SECONDS)
    return job


def enqueue_all(db: Session, *, settings: Settings | None = None) -> int:
    """課題のベクトルを持つユーザーごとに、作り直しのジョブを積む（CLU-18）。積んだ件数を返す。"""
    user_ids = db.scalars(
        select(Conversation.owner_id)
        .distinct()
        .join(PainPoint, PainPoint.conversation_id == Conversation.id)
        .where(PainPoint.embedding.is_not(None))
        .order_by(Conversation.owner_id)
    ).all()
    count = 0
    for user_id in user_ids:
        if enqueue_cluster_rebuild(user_id, settings=settings) is not None:
            count += 1
    return count


_USAGE = (
    "使い方:\n"
    "  uv run python -m app.workers.tasks.clusters <ユーザーID>\n"
    "  uv run python -m app.workers.tasks.clusters --all"
)


def main(argv: list[str], *, settings: Settings | None = None) -> str:
    """コマンドの本体（CLU-18）。表示する文を返す。引数が違えば使い方を出して終わる。

    関数に分けている理由:
        `python -m` で動かすと、このファイルは __main__ という名前で読み込まれる。
        引数の読み分けを __main__ の中に書くとテストから呼べないので、ここに置く。
    """
    try:
        if argv == ["--all"]:
            with SessionLocal() as session:
                total = enqueue_all(session, settings=settings)
            return f"{total} 件のジョブを積みました"
        if len(argv) == 1 and argv[0].isdigit():
            queued = enqueue_cluster_rebuild(int(argv[0]), settings=settings)
            if queued is None:
                return "待っているジョブがあるので積みませんでした"
            return f"ジョブを積みました: {queued.id}"
    except RedisError as error:
        sys.exit(f"Redis に接続できません: {error}")
    sys.exit(_USAGE)


if __name__ == "__main__":
    # import をここに書く理由は app/workers/tasks/ping.py と同じ
    # （__main__ の関数を積むと、worker が import できない名前で保存される）
    from app.workers.tasks.clusters import main as importable_main

    print(importable_main(sys.argv[1:]))
