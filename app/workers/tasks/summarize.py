"""文字起こしを要約するジョブ（Issue #26）。

仕様は docs/specs/summary.md §5、理由は docs/18-summary.md。

このジョブがやること:
    1. 会話記録を DB から読む
    2. 文字起こしを Ollama（自分たちの機械の LLM）に渡して要約を作る
    3. summary に保存する

文字起こしのジョブ（app/workers/tasks/transcribe.py）が、文字起こしを
保存できたときにこのジョブを積む（SUM-12）。

手で試す:
    uv run python -m app.workers.tasks.summarize <会話記録ID> <ユーザーID>
    → 表示されたジョブ ID を、そのユーザーでログインして GET /jobs/{id} で確かめる
    （worker が動いていること: uv run python -m app.workers）
"""

import logging
import sys

from redis.exceptions import RedisError

from app.core.config import get_settings
from app.core.summarize import summarize_transcript
from app.crud.processing import mark_queued
from app.db.engine import SessionLocal
from app.models.conversation import Conversation
from app.models.processing_step import ProcessingStepName
from app.workers.processing import mark_done, mark_failed, track
from app.workers.queue import enqueue
from app.workers.tasks.classify import (
    CLASSIFY_TIMEOUT_SECONDS,
    classify_conversation,
)
from app.workers.tasks.pain_points import extract_pain_points

logger = logging.getLogger(__name__)

# このジョブの時間の上限（SUM-13）。
#
# 既定は 10 分（app/workers/queue.py の JOB_TIMEOUT_SECONDS）だが、
# CPU での生成は遅く、長い文字起こしでは足りない。
#
# 1 時間にした根拠（実機での計測。docs/18-summary.md §7）:
#   qwen2.5:3b で、2,500 文字のかたまり 1 つに約 100 秒かかった。
#   上限いっぱいの 12,000 文字なら 5 分割 + まとめで 10 分前後。
#   既定を 7b に上げるとその 2〜3 倍になるため、30 分では足りないことがある。
#
# 文字起こし（2 時間）より短いのは、要約に渡す量に上限があるため
# （SUMMARY_MAX_INPUT_CHARS。音声の長さに比例して延びるわけではない）。
SUMMARIZE_TIMEOUT_SECONDS = 60 * 60


def summarize_conversation(conversation_id: int, user_id: int, attempt: int | None = None) -> str:
    """要約のジョブ。工程の状態を記録しながら本体を動かす（#70。PROC-11）。

    本体（_run_summarize_conversation）と分けている理由:
        running にする・失敗したら failed にする、は 要約そのものとは別の仕事。
        本体の中に混ぜると、どこまでが要約の処理か読みづらくなる。
        with で囲めば、途中で return しても例外で抜けても記録が残る。

    attempt について（PROC-13）:
        積んだ側が渡す試行番号。行の番号と違うジョブは「古い試行」なので、
        状態を書き換えない。渡されない場合（手で積んだとき）は番号を見ない。
    """
    with track(conversation_id, ProcessingStepName.SUMMARY, attempt=attempt):
        return _run_summarize_conversation(conversation_id, user_id, attempt)


def _run_summarize_conversation(
    conversation_id: int, user_id: int, attempt: int | None = None
) -> str:
    """会話記録の文字起こしを要約し、summary に保存する。

    戻り値:
        保存した文字数だけ（要約の本文は Redis に残さない。JOB-11、SUM-14）。

    引数を ID だけにしている理由:
        文字起こしのジョブと同じ。RQ はジョブの引数を Redis に保存するので、
        会話の中身を渡さず、必要なものは worker が取りに行く。

    user_id を受け取る理由:
        要約のあとにタグと業界の推定のジョブを積む（ATG-03）ときに、
        「誰が積んだか」を引き継ぐため（JOB-03）。

    会話記録が無い・文字起こしが無い場合（SUM-17）:
        例外にせず、何もせずに終わる（ジョブは成功扱い）。
        やり直しても結果が変わらないため、失敗として扱う意味がない。

    Ollama に繋がらない・モデルが無い場合（SUM-18）:
        OllamaError がそのまま外に出て、ジョブは失敗になる。
        こちらは直してから積み直せば成功するので、気づけるようにする。
    """
    settings = get_settings()

    with SessionLocal() as db:
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            logger.warning("会話記録が見つかりません: id=%s", conversation_id)
            return "会話記録が見つかりません"
        if not conversation.transcript:
            logger.warning("文字起こしがありません: id=%s", conversation_id)
            return "文字起こしがありません"

        transcript = conversation.transcript

    summary = summarize_transcript(transcript, settings=settings)

    with SessionLocal() as db:
        # 読み直す理由は文字起こしのジョブと同じ（生成の間に削除・編集されうる）
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            logger.warning("要約の生成中に会話記録が削除されました: id=%s", conversation_id)
            return "会話記録が削除されました"
        # 空のときだけ保存する（SUM-15）。
        # summary は PATCH /conversations/{id} で編集できる項目なので、
        # 生成を待っている間に手で書かれた内容を上書きしない（TRN-17 と同じ理由）
        if conversation.summary is not None:
            logger.warning(
                "要約の生成中に summary が埋まっていたため保存しません: id=%s", conversation_id
            )
            return "すでに要約があるため保存しませんでした"
        conversation.summary = summary
        db.commit()
    mark_done(conversation_id, ProcessingStepName.SUMMARY, attempt=attempt)

    logger.info("要約を保存しました: id=%s / %d 文字", conversation_id, len(summary))

    # 要約を材料にするジョブを 2 つ積む（タグと業界の推定 ATG-03、課題の抽出 PAIN-12）。
    #
    # ここで積む理由:
    #   どちらも材料は要約なので、保存できたときにだけ積む。
    #   保存しなかったとき（手で書かれていた・削除された）は積まない。
    #
    # 積めなかったときに失敗にしない理由:
    #   要約の保存は終わっているので、ジョブ全体は成功として扱う。
    #   それぞれ `uv run python -m app.workers.tasks.classify <ID> <ユーザーID>`、
    #   `uv run python -m app.workers.tasks.pain_points <ID> <ユーザーID>` で積み直せる
    #   （文字起こしのジョブが要約のジョブを積むときと同じ扱い。TRN-19）
    #
    # 1 つずつ try にする理由:
    #   片方を積めなかったからといって、もう片方まで積まないと、直す手間が増えるだけになる
    not_enqueued: list[str] = []
    with SessionLocal() as db:
        classification_attempt = mark_queued(db, conversation_id, ProcessingStepName.CLASSIFICATION)
    try:
        enqueue(
            classify_conversation,
            conversation_id,
            user_id,
            classification_attempt,
            user_id=user_id,
            timeout=CLASSIFY_TIMEOUT_SECONDS,
            settings=settings,
        )
    except RedisError:
        mark_failed(
            conversation_id, ProcessingStepName.CLASSIFICATION, attempt=classification_attempt
        )
        logger.exception("推定のジョブを積めませんでした: id=%s", conversation_id)
        not_enqueued.append("推定")
    with SessionLocal() as db:
        pain_points_attempt = mark_queued(db, conversation_id, ProcessingStepName.PAIN_POINTS)
    try:
        # 時間の上限は既定のまま（PAIN-14）
        enqueue(
            extract_pain_points,
            conversation_id,
            user_id,
            pain_points_attempt,
            user_id=user_id,
            settings=settings,
        )
    except RedisError:
        mark_failed(conversation_id, ProcessingStepName.PAIN_POINTS, attempt=pain_points_attempt)
        logger.exception("課題の抽出のジョブを積めませんでした: id=%s", conversation_id)
        not_enqueued.append("課題の抽出")
    if not_enqueued:
        return f"{len(summary)} 文字（{'・'.join(not_enqueued)}のジョブは積めませんでした）"

    return f"{len(summary)} 文字"


if __name__ == "__main__":
    # import をここに書く理由は app/workers/tasks/ping.py と同じ
    # （enqueue は、要約のあとのジョブを積むためにモジュールの先頭で import 済み）
    from app.workers.tasks.summarize import (
        summarize_conversation as importable_summarize,
    )

    if len(sys.argv) < 3:
        sys.exit("使い方: uv run python -m app.workers.tasks.summarize <会話記録ID> <ユーザーID>")
    target_id = int(sys.argv[1])
    owner_id = int(sys.argv[2])
    job = enqueue(
        importable_summarize,
        target_id,
        owner_id,
        user_id=owner_id,
        timeout=SUMMARIZE_TIMEOUT_SECONDS,
    )
    print(f"ジョブを積みました: {job.id}（会話記録 {target_id}）")
