"""要約からタグと業界を推定するジョブ（Issue #29）。

仕様は docs/specs/auto-tagging.md §6、理由は docs/19-auto-tagging.md。

このジョブがやること:
    1. 会話記録と、その要約を DB から読む
    2. Ollama（自分たちの機械の LLM）に要約を渡し、業界とタグを選ばせる
    3. 会話と参加者の名刺にタグを付け、業界が空の名刺にだけ業界を入れる
    4. 推定したことを classified_at に記録する（2 回目は何もしない）

要約のジョブ（app/workers/tasks/summarize.py）が、要約を保存できたときに
このジョブを積む（ATG-03）。

手で試す:
    uv run python -m app.workers.tasks.classify <会話記録ID> <ユーザーID>
"""

import logging
import sys

from app.core.classification import classify_summary
from app.core.config import get_settings
from app.crud import card as crud_card
from app.crud import conversation as crud_conversation
from app.crud import tag as crud_tag
from app.db.engine import SessionLocal
from app.models.conversation import Conversation
from app.models.processing_step import ProcessingStepName
from app.workers.processing import mark_done, track

logger = logging.getLogger(__name__)

# このジョブの時間の上限（ATG-17）。
#
# 要約（1 時間）より短くしている理由:
#   入力は要約（数百文字）だけで、生成も 2 行。
#   会話の長さに比例して延びることはない。
CLASSIFY_TIMEOUT_SECONDS = 30 * 60


def classify_conversation(conversation_id: int, user_id: int, attempt: int | None = None) -> str:
    """業界とタグの推定のジョブ。工程の状態を記録しながら本体を動かす（#70。PROC-11）。

    本体（_run_classify_conversation）と分けている理由:
        running にする・失敗したら failed にする、は 業界とタグの推定そのものとは別の仕事。
        本体の中に混ぜると、どこまでが業界とタグの推定の処理か読みづらくなる。
        with で囲めば、途中で return しても例外で抜けても記録が残る。

    attempt について（PROC-13）:
        積んだ側が渡す試行番号。行の番号と違うジョブは「古い試行」なので、
        状態を書き換えない。渡されない場合（手で積んだとき）は番号を見ない。
    """
    with track(conversation_id, ProcessingStepName.CLASSIFICATION, attempt=attempt):
        return _run_classify_conversation(conversation_id, user_id, attempt)


def _run_classify_conversation(
    conversation_id: int, user_id: int, attempt: int | None = None
) -> str:
    """会話記録の要約から業界とタグを推定し、名刺に反映する。

    戻り値:
        付けたタグの数と、業界を入れたかどうかだけ（ATG-18）。
        業界名やタグ名は Redis に残さない（JOB-11）。

    user_id を受け取る理由:
        いまは使っていないが、文字起こし・要約と引数の形を揃えてある。
        このジョブから更に別のジョブを積むときに、持ち主を引き継げるようにしておく
        （JOB-03。要約のジョブが引き継いでいるのと同じ理由）。

    会話記録が無い・要約が無い場合（ATG-19）:
        何もせずに成功として終わる。やり直しても結果が変わらないため。

    2 回目以降（ATG-16）:
        classified_at が入っていれば何もしない。
        これが無いと、ジョブが積み直されるたびに、
        利用者が外した自動タグが復活する（ATG-12）。
    """
    settings = get_settings()

    with SessionLocal() as db:
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            logger.warning("会話記録が見つかりません: id=%s", conversation_id)
            return "会話記録が見つかりません"
        if conversation.classified_at is not None:
            logger.info("すでに推定済みです: id=%s", conversation_id)
            return "すでに推定済みです"
        if not conversation.summary:
            logger.warning("要約がありません: id=%s", conversation_id)
            return "要約がありません"

        summary = conversation.summary

    # Ollama に繋がらない・モデルが無い場合は OllamaError が外に出て、
    # ジョブが失敗になる（ATG-20）。直してから積み直せば成功する
    result = classify_summary(summary, settings=settings)

    with SessionLocal() as db:
        # 推定中はロックせず、書き込み時だけ直列化する。同時実行でも手で外したタグを戻さない。
        conversation = db.get(
            Conversation, conversation_id, with_for_update=True, populate_existing=True
        )
        if conversation is None:
            logger.warning("推定中に会話記録が削除されました: id=%s", conversation_id)
            return "会話記録が削除されました"
        if conversation.classified_at is not None:
            # 同じ会話記録のジョブが 2 つ並んだ場合。先に書いた方を残す
            logger.info("推定中に他のジョブが推定を終えていました: id=%s", conversation_id)
            return "すでに推定済みです"

        if conversation.summary != summary:
            raise RuntimeError("推定中に要約が変わりました。最新の要約で再試行してください。")

        # 参加者全員の名刺に反映する（#67。PART-43）。
        # 会話の内容はその場にいた全員に関係するので、1 人目だけに付けると
        # 「同じ会話から推定したのに、名刺によってタグが違う」状態になる。
        # 参加者が 0 人の会話（未割当。PART-13）では付ける相手がいないため、
        # 推定済みの印だけを付けて終わる
        industry_set = 0
        for card in conversation.participants:
            if result.industry is not None and crud_card.set_card_industry_if_empty(
                db, card, result.industry
            ):
                industry_set += 1
        meeting_tags, attached = crud_tag.attach_tags_automatically(db, conversation, result.tags)
        crud_conversation.mark_conversation_classified(db, conversation)
    mark_done(conversation_id, ProcessingStepName.CLASSIFICATION, attempt=attempt)

    logger.info(
        "推定を反映しました: id=%s / 会話タグ %d 個 / 名刺タグ %d 個 / 業界を入れた名刺 %d 枚",
        conversation_id,
        meeting_tags,
        attached,
        industry_set,
    )
    return f"会話タグ {meeting_tags} 個 / 名刺タグ {attached} 個 / 業界 {industry_set} 枚"


if __name__ == "__main__":
    # import をここに書く理由は app/workers/tasks/ping.py と同じ
    from app.workers.queue import enqueue
    from app.workers.tasks.classify import (
        classify_conversation as importable_classify,
    )

    if len(sys.argv) < 3:
        sys.exit("使い方: uv run python -m app.workers.tasks.classify <会話記録ID> <ユーザーID>")
    target_id = int(sys.argv[1])
    owner_id = int(sys.argv[2])
    job = enqueue(
        importable_classify,
        target_id,
        owner_id,
        user_id=owner_id,
        timeout=CLASSIFY_TIMEOUT_SECONDS,
    )
    print(f"ジョブを積みました: {job.id}（会話記録 {target_id}）")
