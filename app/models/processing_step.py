"""AI 処理の工程の状態（processing_steps テーブル）のモデル定義。

仕様は docs/specs/processing.md 第 3 章、理由は docs/30-processing-status.md。
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ProcessingStepName(StrEnum):
    """工程の識別子（PROC-01）。

    StrEnum にする理由:
        API の値（文字列）としてそのまま使い、DB にも同じ値を入れる。
        値と名前が一致するので、どちらを見ても同じものだと分かる
        （DraftPurpose・TagSource と同じ）。
    """

    TRANSCRIPTION = "transcription"
    SUMMARY = "summary"
    PAIN_POINTS = "pain_points"
    CLASSIFICATION = "classification"


class ProcessingStatus(StrEnum):
    """保存する状態（PROC-04）。

    blocked と skipped が無い理由:
        「前の工程の待ち」「対象外」は、他の場所（前の工程の状態・録音の有無・
        参加名刺の有無）から決まる。保存すると二重に持つことになり、
        どちらが正かを決める必要が出る。読むときに決める（PROC-20）。
    """

    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class ProcessingStep(Base):
    """ある会話のある工程が、いまどこまで進んでいるか（#70）。

    ジョブの状態照会（GET /jobs/{job_id}）と別に持つ理由:
        RQ はジョブの情報を Redis に一定時間しか残さない。アプリを再起動したあとや
        時間がたったあとでも「文字起こしは終わったのか」を答えられるように、
        工程の状態は DB に持つ（詳細は docs/30-processing-status.md）。

    会話の列（transcript・summary）だけでは足りない理由:
        値が入っていれば「終わった」ことは分かるが、「動いている」「失敗した」が
        分からない。失敗したまま何も起きない状態と、処理中の区別がつかないと、
        画面は「待機中」を出し続けることになる。
    """

    __tablename__ = "processing_steps"

    # ondelete="CASCADE": 会話を消すと、その工程の記録も DB が消す
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        primary_key=True,
    )

    # 工程の識別子（PROC-01）。StrEnum の値をそのまま入れる
    step: Mapped[str] = mapped_column(String(20), primary_key=True)

    status: Mapped[str] = mapped_column(String(16))

    # 試行番号（PROC-03）。最初の受け付けで 1。
    # 古い試行の結果で新しい状態を上書きしないための目印にも使う（PROC-13）
    attempt: Mapped[int] = mapped_column(Integer, default=0)

    # 受け付けたジョブの ID。調査用に残すだけで、API では返さない
    job_id: Mapped[str | None] = mapped_column(String(64), default=None)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    def __repr__(self) -> str:
        """デバッグ時に中身が分かる表示にする。"""
        return (
            f"<ProcessingStep conversation_id={self.conversation_id} "
            f"step={self.step} status={self.status} attempt={self.attempt}>"
        )
