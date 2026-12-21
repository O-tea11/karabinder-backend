"""AI 処理の工程の状態（processing_steps）の DB 操作。

仕様は docs/specs/processing.md、理由は docs/30-processing-status.md。

route とジョブの両方から呼ぶ:
    受け付け（queued）は route とジョブの積む側、
    running・done・failed はジョブ自身が記録する（PROC-10・PROC-11）。
"""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.processing import ProcessingInputs, ResolvedStep, resolve_steps
from app.crud.recording import count_recordings
from app.models.conversation import Conversation
from app.models.processing_step import ProcessingStatus, ProcessingStep, ProcessingStepName


def get_steps(db: Session, conversation_id: int) -> dict[str, ProcessingStep]:
    """その会話の工程の状態を、工程名をキーにして返す。

    辞書にする理由:
        読む側（状態を組み立てるところ）は「この工程の行はあるか」を
        工程ごとに引く。配列のまま渡すと、呼ぶ側で毎回探すことになる。
    """
    rows = db.scalars(
        select(ProcessingStep).where(ProcessingStep.conversation_id == conversation_id)
    ).all()
    return {row.step: row for row in rows}


def mark_queued(
    db: Session,
    conversation_id: int,
    step: ProcessingStepName,
    *,
    job_id: str | None = None,
) -> int:
    """工程を「受け付けた」にして、試行番号を 1 つ進める（PROC-10）。進めた後の番号を返す。

    INSERT ... ON CONFLICT DO UPDATE にする理由:
        その工程の行は、初回は無く、2 回目以降はある。
        「あるか確かめてから入れる／更新する」と 2 段になり、
        同時に積まれたときに両方が「無い」と判断して片方が主キーの違反で落ちる
        （タグの TAG-15 と同じ理由。こちらは更新もするので DO UPDATE）。

    attempt を DB 側で足す理由（PROC-13）:
        読んでから足して書くと、同時に動いたときに同じ番号になる。
        processing_steps.attempt + 1 を SQL の中で計算すれば、行のロックの中で済む。

    返り値を使う側:
        ジョブに「自分の試行番号」を渡す。ジョブは終わるときに、行の attempt と
        自分の番号が同じときだけ書き込む（古い試行の結果で上書きしない）。
    """
    statement = (
        insert(ProcessingStep)
        .values(
            conversation_id=conversation_id,
            step=step.value,
            status=ProcessingStatus.QUEUED.value,
            attempt=1,
            job_id=job_id,
        )
        .on_conflict_do_update(
            index_elements=[ProcessingStep.conversation_id, ProcessingStep.step],
            set_={
                "status": ProcessingStatus.QUEUED.value,
                "attempt": ProcessingStep.attempt + 1,
                "job_id": job_id,
            },
        )
        .returning(ProcessingStep.attempt)
    )
    attempt = db.scalar(statement)
    db.commit()
    assert attempt is not None  # RETURNING があるので必ず返る
    return attempt


def mark_status(
    db: Session,
    conversation_id: int,
    step: ProcessingStepName,
    status: ProcessingStatus,
    *,
    attempt: int | None = None,
) -> bool:
    """工程の状態を書き換える（PROC-11）。書き換えたら True。

    attempt を渡す理由（PROC-13）:
        ジョブは自分の試行番号を持って動く。行の attempt と違っていれば、
        そのジョブは「古い試行」なので書き込まない。
        録り直しや再実行で 2 つのジョブが並んだときに、古い方が
        新しい方の状態を上書きしないようにする。

    行が無い場合:
        受け付けを記録していない工程（手で積んだジョブなど）。
        何もせず False を返す。状態を知らないまま running にすると、
        attempt が 0 のまま「処理中」に見えてしまう。
    """
    row = db.get(ProcessingStep, {"conversation_id": conversation_id, "step": step.value})
    if row is None:
        return False
    if attempt is not None and row.attempt != attempt:
        return False
    row.status = status.value
    db.commit()
    return True


def delete_steps(db: Session, conversation_id: int, steps: Sequence[ProcessingStepName]) -> None:
    """指定した工程の記録を消す（録り直しで最初からやり直すときに使う）。

    消す理由:
        録音を録り直すと、前の文字起こし・要約の状態は意味を失う
        （TRN-18 で transcript も空に戻している）。
        残すと「done のままなのに中身が無い」状態になる。
    """
    for step in steps:
        row = db.get(ProcessingStep, {"conversation_id": conversation_id, "step": step.value})
        if row is not None:
            db.delete(row)
    db.commit()


def build_processing_read(db: Session, conversation: Conversation) -> dict[str, ResolvedStep]:
    """会話の状態を集めて、工程ごとの状態を組み立てる（PROC-20）。

    crud に置いている理由:
        材料（録音の本数・課題の有無）を DB から集める必要がある。
        規則そのものは app/core/processing.py にあり、ここは材料を渡すだけ。

    録音がそろっているかの見方:
        旧方式（recording_count が 0）は、audio_key があれば「そろっている」。
        新方式は、届いた本数が予定の本数に達しているか（REC-39 と同じ判定）。
    """
    stored = {
        step: (row.status, row.attempt) for step, row in get_steps(db, conversation.id).items()
    }
    if conversation.recording_count > 0:
        arrived = count_recordings(db, conversation.id)
        has_audio = True
        recordings_complete = arrived >= conversation.recording_count
    else:
        has_audio = conversation.audio_key is not None
        recordings_complete = has_audio

    inputs = ProcessingInputs(
        has_audio=has_audio,
        recordings_complete=recordings_complete,
        has_transcript=bool(conversation.transcript),
        has_summary=bool(conversation.summary),
        has_pain_points=bool(conversation.pain_points),
        is_classified=conversation.classified_at is not None,
        has_participants=bool(conversation.participants),
    )
    return resolve_steps(stored, inputs)


def attempt_of(db: Session, conversation_id: int, step: ProcessingStepName) -> int:
    """その工程の試行番号を返す。行が無ければ 0（PROC-06）。"""
    row = db.get(ProcessingStep, {"conversation_id": conversation_id, "step": step.value})
    return row.attempt if row is not None else 0
