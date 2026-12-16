"""会話の要約から、相手の課題を抜き出すジョブ（Issue #27）。

仕様は docs/specs/pain-points.md §5、理由は docs/19-pain-points.md。

このジョブがやること:
    1. 会話記録の要約を DB から読む
    2. 要約を Ollama（自分たちの機械の LLM）に渡して課題を抜き出す
    3. その会話の課題（pain_points）を全部入れ替える

要約のジョブ（app/workers/tasks/summarize.py）が、要約を保存できたときに
このジョブを積む（PAIN-12）。

手で試す:
    uv run python -m app.workers.tasks.pain_points <会話記録ID> <ユーザーID>
    → 表示されたジョブ ID を、そのユーザーでログインして GET /jobs/{id} で確かめる
    （worker が動いていること: uv run python -m app.workers）
"""

import logging
import sys

from app.core.config import get_settings
from app.core.pain_points import extract_pain_points_from_summary
from app.db.engine import SessionLocal
from app.models.conversation import Conversation
from app.models.pain_point import PainPoint

logger = logging.getLogger(__name__)


def extract_pain_points(conversation_id: int) -> str:
    """会話記録の要約から課題を抜き出し、pain_points を入れ替える。

    戻り値:
        保存した件数だけ（課題の本文は Redis に残さない。JOB-11、PAIN-19）。

    時間の上限を既定（10 分）のままにしている理由（PAIN-14）:
        読むのは 5 行ほどの要約で、問い合わせは 1 回だけ。
        要約のジョブ（60 分）と違い、会話の長さで時間が延びない。

    会話記録が無い・要約が無い場合（PAIN-17）:
        例外にせず、何もせずに終わる（ジョブは成功扱い）。
        やり直しても結果が変わらないため、失敗として扱う意味がない。

    Ollama に繋がらない・モデルが無い場合（PAIN-18）:
        OllamaError がそのまま外に出て、ジョブは失敗になる。
        前の課題は消さずに残る（入れ替えは生成に成功してから行うため）。
    """
    settings = get_settings()

    with SessionLocal() as db:
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            logger.warning("会話記録が見つかりません: id=%s", conversation_id)
            return "会話記録が見つかりません"
        if not conversation.summary:
            logger.warning("要約がありません: id=%s", conversation_id)
            return "要約がありません"
        summary = conversation.summary

    points = extract_pain_points_from_summary(summary, settings=settings)

    with SessionLocal() as db:
        # 読み直す理由は要約のジョブと同じ（生成の間に削除・編集されうる）
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            logger.warning("課題の抽出中に会話記録が削除されました: id=%s", conversation_id)
            return "会話記録が削除されました"
        # 要約が変わっていたら保存しない（PAIN-16）。
        #
        # 要約のジョブの「空のときだけ保存する」（SUM-15）と違い、課題は
        # 毎回入れ替えるので「空かどうか」では古い結果を見分けられない。
        # 代わりに「読んだ要約と同じか」で見分ける。違っていれば、
        # 録音が送り直された（要約が空に戻った）か、要約が手で直されたかのどちらかで、
        # 作った課題は今の要約の内容ではない
        if conversation.summary != summary:
            logger.warning("課題の抽出中に要約が変わったため保存しません: id=%s", conversation_id)
            return "要約が変わったため保存しませんでした"

        # 全部入れ替える（PAIN-15）。
        #
        # 消してから flush する理由:
        #   SQLAlchemy は、同じ flush の中では INSERT を DELETE より先に流す。
        #   古い課題（position 0〜2）を残したまま新しい課題（position 0〜1）を足すと、
        #   (conversation_id, position) の一意制約（PAIN-06）に当たる。
        #   先に DELETE だけを流しておけば、新しい行は空いた番号に入る
        conversation.pain_points.clear()
        db.flush()
        conversation.pain_points.extend(
            PainPoint(position=position, text=text) for position, text in enumerate(points)
        )
        db.commit()

    logger.info("課題を保存しました: id=%s / %d 件", conversation_id, len(points))
    return f"{len(points)} 件"


if __name__ == "__main__":
    # import をここに書く理由は app/workers/tasks/ping.py と同じ
    from app.workers.queue import enqueue
    from app.workers.tasks.pain_points import (
        extract_pain_points as importable_extract,
    )

    if len(sys.argv) < 3:
        sys.exit("使い方: uv run python -m app.workers.tasks.pain_points <会話記録ID> <ユーザーID>")
    target_id = int(sys.argv[1])
    owner_id = int(sys.argv[2])
    job = enqueue(importable_extract, target_id, user_id=owner_id)
    print(f"ジョブを積みました: {job.id}（会話記録 {target_id}）")
