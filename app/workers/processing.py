"""ジョブから工程の状態を記録するための小さな入り口（#70。PROC-11）。

ジョブごとに同じ 3 行（running にする・done にする・失敗したら failed にする）を
書くので、1 か所にまとめる。

自分でセッションを開く理由:
    worker には FastAPI の依存関係が無い（JOB-12）。ジョブ本体が使っている
    セッションに相乗りすると、ジョブが rollback したときに状態の記録まで
    巻き戻る。失敗したことは記録として残したいので、別のセッションで書く。
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from app.crud.processing import mark_status
from app.db.engine import SessionLocal
from app.models.processing_step import ProcessingStatus, ProcessingStepName

logger = logging.getLogger(__name__)


def _write(
    conversation_id: int,
    step: ProcessingStepName,
    status: ProcessingStatus,
    *,
    attempt: int | None,
) -> None:
    """状態を 1 つ書く。書けなくてもジョブ本体は続ける。

    例外を外に出さない理由:
        状態の記録は「おまけ」で、文字起こしや要約そのものではない。
        記録に失敗したせいでジョブまで失敗させると、結果が保存されない。
    """
    try:
        with SessionLocal() as db:
            mark_status(db, conversation_id, step, status, attempt=attempt)
    except Exception:
        logger.exception(
            "工程の状態を記録できませんでした: id=%s / step=%s / status=%s",
            conversation_id,
            step.value,
            status.value,
        )


@contextmanager
def track(
    conversation_id: int, step: ProcessingStepName, *, attempt: int | None = None
) -> Iterator[None]:
    """工程を running にし、例外で終わったら failed にする（PROC-11）。

    done にしないのは、「動き終わった」と「結果を保存した」が別だから。
    保存できたところでジョブが mark_done を呼ぶ。

    attempt について（PROC-13）:
        ジョブは自分の試行番号を持って動く。行の attempt と違っていれば
        書き込まない（古い試行が新しい状態を上書きしない）。
        番号が渡されない場合（手で積んだジョブなど）は、番号を見ずに書く。
    """
    _write(conversation_id, step, ProcessingStatus.RUNNING, attempt=attempt)
    try:
        yield
    except Exception:
        _write(conversation_id, step, ProcessingStatus.FAILED, attempt=attempt)
        raise


def mark_done(
    conversation_id: int, step: ProcessingStepName, *, attempt: int | None = None
) -> None:
    """結果を保存できたことを記録する（PROC-11）。"""
    _write(conversation_id, step, ProcessingStatus.DONE, attempt=attempt)


def mark_failed(
    conversation_id: int, step: ProcessingStepName, *, attempt: int | None = None
) -> None:
    """例外ではないが「できなかった」ことを記録する（材料が無い場合など）。"""
    _write(conversation_id, step, ProcessingStatus.FAILED, attempt=attempt)
