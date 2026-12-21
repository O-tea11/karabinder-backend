"""AI 処理の工程の状態を組み立てる（#70）。

仕様は docs/specs/processing.md §5、理由は docs/30-processing-status.md。

app/core/ に置いている理由:
    DB にも HTTP にも触れない、条件の組み立てだけの処理だから
    （app/core/draft_message.py・app/core/idempotency.py と同じ扱い）。
    引数に「材料がそろっているか」を真偽値で受け取ることで、
    規則だけをテストできる。
"""

from dataclasses import dataclass
from enum import StrEnum

from app.models.processing_step import ProcessingStatus, ProcessingStepName


class ResolvedStatus(StrEnum):
    """API が返す状態（PROC-21）。

    保存する 4 つ（ProcessingStatus）に blocked と skipped を足したもの。
    保存する側と返す側で型を分けているのは、「保存しないことにした 2 つ」
    （PROC-04）を取り違えないようにするため。
    """

    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    BLOCKED = "blocked"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class ResolvedStep:
    """1 工程の状態（PROC-20）。"""

    status: ResolvedStatus
    attempt: int
    retryable: bool


@dataclass(frozen=True)
class ProcessingInputs:
    """状態を決めるのに要る材料（PROC-21〜PROC-24）。

    dataclass にまとめている理由:
        真偽値を 6 つも並べて渡すと、呼ぶ側で順番を取り違える。
        名前を付けて渡せば、引数の意味がコードに残る。
    """

    has_audio: bool
    """録音が 1 本でもあるか（旧方式の audio_key か、recording_count が 1 以上）。"""

    recordings_complete: bool
    """予定した本数の録音がそろっているか（旧方式では常に True）。"""

    has_transcript: bool
    has_summary: bool
    has_pain_points: bool
    is_classified: bool
    has_participants: bool


def _stored(
    stored: dict[str, tuple[str, int]], step: ProcessingStepName
) -> tuple[ResolvedStatus, int] | None:
    """保存された状態があれば (状態, 試行番号) を返す。"""
    row = stored.get(step.value)
    if row is None:
        return None
    status, attempt = row
    return ResolvedStatus(status), attempt


def _attempt(stored: dict[str, tuple[str, int]], step: ProcessingStepName) -> int:
    """保存された試行番号。行が無ければ 0（PROC-06）。"""
    row = stored.get(step.value)
    return row[1] if row is not None else 0


def _step(status: ResolvedStatus, attempt: int) -> ResolvedStep:
    """再実行できるかを決めて、1 工程の状態にまとめる（PROC-25）。

    failed のときだけ再実行できる理由:
        queued・running は動いている最中、done は必要がない、
        blocked・skipped は材料が無い。どれも「いま押しても意味がない」ので、
        画面に再実行のボタンを出させない。
    """
    return ResolvedStep(
        status=status,
        attempt=attempt,
        retryable=status is ResolvedStatus.FAILED,
    )


def resolve_steps(
    stored: dict[str, tuple[str, int]], inputs: ProcessingInputs
) -> dict[str, ResolvedStep]:
    """4 つの工程の状態を組み立てる（PROC-20〜PROC-25）。

    判定の順番（PROC-21）:
        ① 対象外（材料が無く、これから作られる見込みも無い）→ skipped
        ② 保存された状態があればそれ（queued / running / done / failed）
        ③ 結果がもうある（手入力・この仕組みより前に作られた）→ done
        ④ 前の工程が終わっていない・録音がそろっていない → blocked
        ⑤ 材料はあるが受け付けていない → blocked（PROC-23）

        ⑤ を queued にしない理由:
            「待機中」に見せると、利用者は待ち続ける。実際には誰も積んでいないので、
            いつまでも進まない。blocked にして「何かが足りない」と伝える。
    """
    # ---- 文字起こし ----
    if (found := _stored(stored, ProcessingStepName.TRANSCRIPTION)) is not None:
        transcription = _step(*found)
    elif inputs.has_transcript:
        # 手で入れた文字起こしがある（PROC-24）。録音が無くても「できている」。
        # has_audio より先に見る理由:
        #   録音が無いだけで skipped にすると、利用者が自分で入れた文字起こしが
        #   「対象外」に見える。材料があるなら done と伝える方が実際に近い
        transcription = _step(ResolvedStatus.DONE, 0)
    elif not inputs.has_audio:
        # 録音が 1 本も無く、文字起こしも無い（メモだけの会話）。対象にならない（PROC-22）
        transcription = _step(
            ResolvedStatus.SKIPPED, _attempt(stored, ProcessingStepName.TRANSCRIPTION)
        )
    else:
        transcription = _step(ResolvedStatus.BLOCKED, 0)

    # ---- 要約 ----
    if transcription.status is ResolvedStatus.SKIPPED and not inputs.has_transcript:
        summary = _step(ResolvedStatus.SKIPPED, _attempt(stored, ProcessingStepName.SUMMARY))
    elif (found := _stored(stored, ProcessingStepName.SUMMARY)) is not None:
        summary = _step(*found)
    elif inputs.has_summary:
        summary = _step(ResolvedStatus.DONE, 0)
    else:
        summary = _step(ResolvedStatus.BLOCKED, 0)

    # ---- 課題の抽出 ----
    if summary.status is ResolvedStatus.SKIPPED and not inputs.has_summary:
        pain_points = _step(
            ResolvedStatus.SKIPPED, _attempt(stored, ProcessingStepName.PAIN_POINTS)
        )
    elif (found := _stored(stored, ProcessingStepName.PAIN_POINTS)) is not None:
        pain_points = _step(*found)
    elif inputs.has_pain_points:
        pain_points = _step(ResolvedStatus.DONE, 0)
    else:
        pain_points = _step(ResolvedStatus.BLOCKED, 0)

    # ---- 業界とタグの推定 ----
    if not inputs.has_participants:
        # 付ける相手の名刺が無い（PROC-22）。推定しても書き込む先が無い
        classification = _step(
            ResolvedStatus.SKIPPED, _attempt(stored, ProcessingStepName.CLASSIFICATION)
        )
    elif summary.status is ResolvedStatus.SKIPPED and not inputs.has_summary:
        classification = _step(
            ResolvedStatus.SKIPPED, _attempt(stored, ProcessingStepName.CLASSIFICATION)
        )
    elif (found := _stored(stored, ProcessingStepName.CLASSIFICATION)) is not None:
        classification = _step(*found)
    elif inputs.is_classified:
        classification = _step(ResolvedStatus.DONE, 0)
    else:
        classification = _step(ResolvedStatus.BLOCKED, 0)

    return {
        ProcessingStepName.TRANSCRIPTION.value: transcription,
        ProcessingStepName.SUMMARY.value: summary,
        ProcessingStepName.PAIN_POINTS.value: pain_points,
        ProcessingStepName.CLASSIFICATION.value: classification,
    }


__all__ = [
    "ProcessingInputs",
    "ProcessingStatus",
    "ResolvedStatus",
    "ResolvedStep",
    "resolve_steps",
]
