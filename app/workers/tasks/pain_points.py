"""会話の要約から、相手の課題を抜き出すジョブ（Issue #27）。

仕様は docs/specs/pain-points.md §5、理由は docs/20-pain-points.md。

このジョブがやること:
    1. 会話記録の要約を DB から読む
    2. 要約を Ollama（自分たちの機械の LLM）に渡して課題を抜き出す
    3. その会話の課題（pain_points）を全部入れ替える

要約のジョブ（app/workers/tasks/summarize.py）が、要約を保存できたときに
このジョブを積む（PAIN-12）。課題を保存したら、ベクトルのジョブ
（app/workers/tasks/embeddings.py）を積む（docs/specs/embeddings.md EMB-12）。

手で試す:
    uv run python -m app.workers.tasks.pain_points <会話記録ID> <ユーザーID>
    → 表示されたジョブ ID を、そのユーザーでログインして GET /jobs/{id} で確かめる
    （worker が動いていること: uv run python -m app.workers）
"""

import logging
import sys

from redis.exceptions import RedisError
from sqlalchemy import delete

from app.core.config import get_settings
from app.core.pain_points import extract_pain_points_from_summary
from app.db.engine import SessionLocal
from app.models.conversation import Conversation
from app.models.pain_point import PainPoint
from app.models.processing_step import ProcessingStepName
from app.workers.processing import mark_done, track
from app.workers.queue import enqueue
from app.workers.tasks.embeddings import embed_conversation

logger = logging.getLogger(__name__)


def extract_pain_points(conversation_id: int, user_id: int, attempt: int | None = None) -> str:
    """課題の抽出のジョブ。工程の状態を記録しながら本体を動かす（#70。PROC-11）。

    本体（_run_extract_pain_points）と分けている理由:
        running にする・失敗したら failed にする、は 課題の抽出そのものとは別の仕事。
        本体の中に混ぜると、どこまでが課題の抽出の処理か読みづらくなる。
        with で囲めば、途中で return しても例外で抜けても記録が残る。

    attempt について（PROC-13）:
        積んだ側が渡す試行番号。行の番号と違うジョブは「古い試行」なので、
        状態を書き換えない。渡されない場合（手で積んだとき）は番号を見ない。
    """
    with track(conversation_id, ProcessingStepName.PAIN_POINTS, attempt=attempt):
        return _run_extract_pain_points(conversation_id, user_id, attempt)


def _run_extract_pain_points(conversation_id: int, user_id: int, attempt: int | None = None) -> str:
    """会話記録の要約から課題を抜き出し、pain_points を入れ替える。

    戻り値:
        保存した件数だけ（課題の本文は Redis に残さない。JOB-11、PAIN-19）。

    user_id を受け取る理由（PAIN-13、EMB-13）:
        課題を保存したあとにベクトルのジョブを積むときに、
        「誰が積んだか」を引き継ぐため（JOB-03）。要約のジョブと同じ形。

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
        # 読み直す理由は要約のジョブと同じ（生成の間に削除・編集されうる）。
        #
        # 行をロックする理由（with_for_update）:
        #   下で「要約が読んだときと同じか」を確かめてから課題を書き込む。
        #   その間に録音の送り直しが要約を空にして課題を消すと、
        #   このジョブが古い要約から作った課題を、そのあとで書いてしまう。
        #   ロックしておけば、送り直しはこのジョブの commit まで待ち、
        #   そのあとで（このジョブが書いた分も含めて）課題を消す（app/crud/conversation.py）。
        #   送り直しが先にロックを取っていれば、こちらが待ち、空になった要約を見て保存しない。
        #
        # populate_existing=True: ロックを待っている間に書き換わった値を確実に読み直す
        conversation = db.get(
            Conversation, conversation_id, with_for_update=True, populate_existing=True
        )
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
        # conversation.pain_points.clear() ではなく DB に DELETE を頼む理由:
        #   リストから外して消すと、消えるのは「このセッションで読み込んだ課題」だけになる。
        #   DB に「この会話の課題を全部」と頼めば、いつ書かれた行でも消せる
        #   （録音の送り直しの側と同じ。app/crud/conversation.py）。
        #
        # DELETE を INSERT より先に流す理由:
        #   古い課題（position 0〜2）を残したまま新しい課題（position 0〜1）を足すと、
        #   (conversation_id, position) の一意制約（PAIN-06）に当たる。
        #   db.execute の DELETE はその場で流れ、下の INSERT は commit のときに流れるので、
        #   新しい行は空いた番号に入る
        db.execute(delete(PainPoint).where(PainPoint.conversation_id == conversation_id))
        # 読み込み済みのリストは古いので捨てる
        db.expire(conversation, ["pain_points"])
        db.add_all(
            PainPoint(conversation_id=conversation_id, position=position, text=text)
            for position, text in enumerate(points)
        )
        db.commit()

    logger.info("課題を保存しました: id=%s / %d 件", conversation_id, len(points))
    mark_done(conversation_id, ProcessingStepName.PAIN_POINTS, attempt=attempt)

    # ベクトルのジョブを積む（EMB-12）。
    #
    # ここで積む理由:
    #   要約と課題がそろったところで、1 回でまとめて変換するため（EMB-14）。
    #   課題が 0 件でも積む（要約のベクトルは課題の有無によらず要る）。
    #   保存しなかったとき（会話記録が無い・要約が変わった）は積まない。
    #   要約が変わったときは、書き換えた側（PATCH）が積んでいる（EMB-10）。
    #
    # 積めなかったときに失敗にしない理由は要約のジョブと同じ（SUM-24・SUM-25）:
    #   課題の保存は終わっている。ベクトルは NULL のまま残り、
    #   `uv run python -m app.workers.tasks.embeddings --missing` で作り直せる
    try:
        enqueue(embed_conversation, conversation_id, user_id=user_id, settings=settings)
    except RedisError:
        logger.exception("ベクトルのジョブを積めませんでした: id=%s", conversation_id)
        return f"{len(points)} 件（ベクトルのジョブは積めませんでした）"

    return f"{len(points)} 件"


if __name__ == "__main__":
    # import をここに書く理由は app/workers/tasks/ping.py と同じ
    # （enqueue は、ベクトルのジョブを積むためにモジュールの先頭で import 済み）
    from app.workers.tasks.pain_points import (
        extract_pain_points as importable_extract,
    )

    if len(sys.argv) < 3:
        sys.exit("使い方: uv run python -m app.workers.tasks.pain_points <会話記録ID> <ユーザーID>")
    target_id = int(sys.argv[1])
    owner_id = int(sys.argv[2])
    job = enqueue(importable_extract, target_id, owner_id, user_id=owner_id)
    print(f"ジョブを積みました: {job.id}（会話記録 {target_id}）")
