"""要約と課題のベクトルを作って保存するジョブ（docs/specs/embeddings.md §5）。

理由は docs/21-embeddings.md。

流れ:
    課題の抽出のジョブが課題を保存する、または要約が手で書き換えられる
      → このジョブが積まれる
      → 要約と課題のうち、ベクトルが NULL のものだけを Ollama で変換して保存する

「NULL のものだけ」にしている理由（EMB-05・EMB-14）:
    どこから積まれても（抽出のあと・要約の書き換え・既存分のコマンド）同じ動きにするため。
    作り済みのものは作り直さないので、同じ会話記録に何度積まれても結果は変わらない。
"""

import logging

from sqlalchemy import select
from sqlalchemy.orm import undefer

from app.core.config import get_settings
from app.core.embeddings import embed_texts, has_summary_text
from app.db.engine import SessionLocal
from app.models.conversation import Conversation
from app.models.pain_point import PainPoint

logger = logging.getLogger(__name__)


def embed_conversation(conversation_id: int) -> str:
    """会話記録の要約と課題のうち、ベクトルが NULL のものを作って保存する。

    戻り値:
        作った件数だけ（本文もベクトルの値も Redis に残さない。JOB-11、EMB-18）。

    引数を ID だけにしている理由:
        ほかのジョブと同じ。RQ はジョブの引数を Redis に保存するので、
        会話の中身を渡さず、必要なものは worker が取りに行く。
        このジョブは次のジョブを積まないので、user_id も要らない。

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
        # 空かどうかは `is None` で見る（読み出した値は numpy の配列で、`if` に使えない）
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
        db.commit()

    logger.info(
        "ベクトルを保存しました: id=%s / 要約 %d 件・課題 %d 件",
        conversation_id,
        saved_summary,
        len(rows),
    )
    return f"要約 {saved_summary} 件・課題 {len(rows)} 件"
