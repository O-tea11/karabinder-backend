"""要約と課題のベクトルを作って保存するジョブ（docs/specs/embeddings.md §5）。

理由は docs/22-embeddings.md。

流れ:
    課題の抽出のジョブが課題を保存する、または要約が手で書き換えられる
      → このジョブが積まれる
      → 要約と課題のうち、ベクトルが NULL のものだけを Ollama で変換して保存する

手で試す・既にある会話記録に作る:
    uv run python -m app.workers.tasks.embeddings <会話記録ID> <ユーザーID>
        → 1 件だけ積む（EMB-21）
    uv run python -m app.workers.tasks.embeddings --missing
        → ベクトルの足りない会話記録を全部探して積む（EMB-20）
    （worker が動いていること: uv run python -m app.workers）

「NULL のものだけ」にしている理由（EMB-05・EMB-14）:
    どこから積まれても（抽出のあと・要約の書き換え・既存分のコマンド）同じ動きにするため。
    作り済みのものは作り直さないので、同じ会話記録に何度積まれても結果は変わらない。
"""

import logging
import sys

from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.orm import Session, undefer

from app.core.config import Settings, get_settings
from app.core.embeddings import embed_texts, has_summary_text
from app.crud.conversation import list_conversations_missing_embeddings
from app.db.engine import SessionLocal
from app.models.card import Card
from app.models.conversation import Conversation
from app.models.pain_point import PainPoint
from app.workers.queue import enqueue
from app.workers.tasks.clusters import enqueue_cluster_rebuild

logger = logging.getLogger(__name__)


def embed_conversation(conversation_id: int) -> str:
    """会話記録の要約と課題のうち、ベクトルが NULL のものを作って保存する。

    戻り値:
        作った件数だけ（本文もベクトルの値も Redis に残さない。JOB-11、EMB-18）。

    引数を ID だけにしている理由:
        ほかのジョブと同じ。RQ はジョブの引数を Redis に保存するので、
        会話の中身を渡さず、必要なものは worker が取りに行く。
        次に積むグループの作り直し（CLU-11）は名刺の持ち主の分なので、
        user_id も引数に持たず、保存のときに名刺から読む。

    セッションを 2 回に分ける理由:
        変換の間（Ollama の応答待ち）に DB の接続とロックを抱えたままにしないため
        （要約・課題の抽出のジョブと同じ）。そのぶん、保存の前に読み直して確かめる（EMB-15）。

    Ollama に繋がらない・次元数が違う場合（EMB-17）:
        OllamaError がそのまま外に出て、ジョブは失敗になる。
        ベクトルは NULL のまま残るので、直してから積み直せば作られる。
    """
    settings = get_settings()

    with SessionLocal() as db:
        conversation = db.get(
            Conversation,
            conversation_id,
            # deferred の列（ベクトル）を、ここでは 1 回の問い合わせで読む。
            # 読まないと「NULL かどうか」を見るたびに 1 行ずつ問い合わせが出る
            options=[undefer(Conversation.summary_embedding)],
        )
        if conversation is None:
            logger.warning("会話記録が見つかりません: id=%s", conversation_id)
            return "会話記録が見つかりません"

        summary = conversation.summary
        # 「まだ作っていない」は NULL（None）だけ。`is None` で見る（EMB-05）
        needs_summary = conversation.summary_embedding is None and has_summary_text(summary)
        pending = db.execute(
            select(PainPoint.id, PainPoint.text)
            .where(PainPoint.conversation_id == conversation_id, PainPoint.embedding.is_(None))
            .order_by(PainPoint.position)
        ).all()

    # 変換に回す文章。要約を先頭に置き、返ってきたベクトルを同じ順番で対応させる
    texts = ([summary] if needs_summary and summary is not None else []) + [
        text for _, text in pending
    ]
    if not texts:
        logger.info("作るベクトルがありません: id=%s", conversation_id)
        return "要約 0 件・課題 0 件"

    vectors = embed_texts(texts, settings=settings)
    summary_vector = vectors[0] if needs_summary else None
    pain_point_vectors = dict(
        zip(
            (pain_point_id for pain_point_id, _ in pending),
            vectors[int(needs_summary) :],
            strict=True,
        )
    )

    with SessionLocal() as db:
        # 会話記録の行をロックしてから読み直す（EMB-15）。
        #
        # ロックする理由は課題の抽出のジョブと同じ（PAIN-16）:
        #   「要約が変換の前と同じか」を確かめてから書き込むまでの間に、
        #   要約の書き換えや録音の送り直しが割り込むと、古い要約のベクトルが残る。
        #   PATCH と録音の送り直しは同じ行を UPDATE するので、ジョブが書き終えるまで待つ
        #
        # populate_existing=True: ロックを待っている間に書き換わった値を確実に読み直す
        conversation = db.get(
            Conversation, conversation_id, with_for_update=True, populate_existing=True
        )
        if conversation is None:
            logger.warning("ベクトルの作成中に会話記録が削除されました: id=%s", conversation_id)
            return "会話記録が削除されました"

        saved_summary = 0
        # 要約が変わっていたら、要約のベクトルは保存しない。
        # 書き換えた側（PATCH）がもう一度このジョブを積んでいるので、新しい要約のぶんはそちらが作る
        if summary_vector is not None and conversation.summary == summary:
            conversation.summary_embedding = summary_vector
            saved_summary = 1
        elif summary_vector is not None:
            logger.warning(
                "ベクトルの作成中に要約が変わったため保存しません: id=%s", conversation_id
            )

        # 課題は、変換の前に読んだ行のうち、まだあるものにだけ書く。
        # 抜き出し直されると行ごと入れ替わる（PAIN-15）ので、id で見分けられる。
        # 新しい行は NULL のまま残り、抽出のジョブが積んだ次のジョブが作る
        rows = (
            db.execute(
                select(PainPoint).where(PainPoint.id.in_(pain_point_vectors)).with_for_update()
            )
            .scalars()
            .all()
        )
        for row in rows:
            row.embedding = pain_point_vectors[row.id]
        owner_id = db.scalar(select(Card.owner_id).where(Card.id == conversation.card_id))
        db.commit()

    logger.info(
        "ベクトルを保存しました: id=%s / 要約 %d 件・課題 %d 件",
        conversation_id,
        saved_summary,
        len(rows),
    )
    result = f"要約 {saved_summary} 件・課題 {len(rows)} 件"

    # 課題のベクトルを保存したら、持ち主のグループを作り直す（docs/specs/clusters.md CLU-11）。
    #
    # 要約のベクトルだけのときは積まない（グループ分けに使うのは課題のベクトルだけ）。
    # 積めなかったときに失敗にしない理由は課題の抽出のジョブと同じ:
    #   ベクトルの保存は終わっている。グループは
    #   `uv run python -m app.workers.tasks.clusters <ユーザーID>` で作り直せる
    if rows and owner_id is not None:
        try:
            enqueue_cluster_rebuild(owner_id, settings=settings)
        except RedisError:
            logger.exception("グループの作り直しを積めませんでした: user_id=%s", owner_id)
            return f"{result}（グループの作り直しは積めませんでした）"
    return result


def enqueue_missing(db: Session, *, settings: Settings | None = None) -> int:
    """ベクトルの足りない会話記録に、1 件ずつジョブを積む（EMB-20）。積んだ件数を返す。

    1 件ずつのジョブにする理由:
        1 つのジョブで全件を変換すると、途中で Ollama が止まったときに
        どこまで済んだか分からず、ジョブの時間の上限（10 分）にも当たりうる。
        会話記録ごとなら、失敗したものだけが failed に残り、積み直せば続きから作られる
        （作り済みは作り直さない。EMB-05）。

    user_id を名刺の持ち主にする理由:
        GET /jobs/{id} は積んだ本人にだけ見せる（JOB-03）。運用者がコマンドで積んでも、
        結果を見られるのは会話記録の持ち主にしておく。
    """
    targets = list_conversations_missing_embeddings(db)
    for conversation_id, owner_id in targets:
        enqueue(embed_conversation, conversation_id, user_id=owner_id, settings=settings)
    return len(targets)


if __name__ == "__main__":
    # import をここに書く理由は app/workers/tasks/ping.py と同じ
    from app.workers.tasks.embeddings import (
        embed_conversation as importable_embed,
    )
    from app.workers.tasks.embeddings import (
        enqueue_missing as importable_enqueue_missing,
    )

    usage = (
        "使い方:\n"
        "  uv run python -m app.workers.tasks.embeddings <会話記録ID> <ユーザーID>\n"
        "  uv run python -m app.workers.tasks.embeddings --missing"
    )
    if sys.argv[1:] == ["--missing"]:
        with SessionLocal() as session:
            count = importable_enqueue_missing(session)
        print(f"{count} 件のジョブを積みました")
    elif len(sys.argv) == 3:
        target_id = int(sys.argv[1])
        owner_id = int(sys.argv[2])
        job = enqueue(importable_embed, target_id, user_id=owner_id)
        print(f"ジョブを積みました: {job.id}（会話記録 {target_id}）")
    else:
        sys.exit(usage)
