"""AI 処理の進捗（#70）の API 出力スキーマ。

仕様は docs/specs/processing.md §5。
"""

from pydantic import BaseModel, ConfigDict, Field

from app.core.processing import ResolvedStatus


class StepRead(BaseModel):
    """1 工程の状態（PROC-20）。

    from_attributes=True にしている理由:
        app/core/processing.py の ResolvedStep（dataclass）から
        そのまま作れるようにするため（DraftMessageRead と同じ）。
    """

    model_config = ConfigDict(from_attributes=True)

    status: ResolvedStatus = Field(
        description=(
            "工程の状態。queued=待機中、running=処理中、done=完了、failed=失敗、"
            "blocked=前の工程か録音の到着待ち、skipped=対象外"
        ),
        examples=["done"],
    )
    attempt: int = Field(
        description="試行番号。まだ受け付けていなければ 0、初回の受け付けで 1",
        examples=[1],
    )
    retryable: bool = Field(
        description="いま再実行できるか（failed のときだけ true）",
        examples=[False],
    )


class ProcessingRead(BaseModel):
    """GET /conversations/{conversation_id}/processing が返す形（PROC-20）。

    steps を辞書にしている理由:
        フロントは工程ごとに決まった場所を描く（文字起こしの行・要約の行…）。
        配列だと、毎回 step の値で探すことになる。
        工程は 4 つで増減しないので、キーで引ける形にする。
    """

    conversation_id: int = Field(description="会話記録の ID", examples=[46])
    steps: dict[str, StepRead] = Field(
        description=("工程ごとの状態。キーは transcription・summary・pain_points・classification"),
    )
