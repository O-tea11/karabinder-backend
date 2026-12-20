"""会話の録音（recordings テーブル）のモデル定義。

仕様は docs/specs/conversation-notes-recordings.md 第 4 章、
理由は docs/29-conversation-notes-recordings.md。
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Recording(Base):
    """会話の録音 1 本（#69。REC-09〜REC-11）。

    1 本ずつ受け取る理由（REC-10）:
        会話の途中で録音を止めて、また始めることがある。端末で 1 つに結合させると、
        途中で通信が切れたときに全体を送り直すことになる。
        1 本ずつなら、届かなかった分だけ送り直せる。

    position（何本目か）を持つ理由:
        到着の順番は当てにならない（2 本目が先に届くことがある）。
        再生と文字起こしは録音した順でなければ意味が通らないので、
        端末が決めた位置を一緒に受け取る。

    conversations.audio_key（旧方式）と併存させる理由（REC-13）:
        すでに保存されている録音を壊さないため。recording_count が 0 の会話は
        旧方式として conversations.audio_key を使い、1 以上ならこちらを使う。
    """

    __tablename__ = "recordings"
    __table_args__ = (
        # 同じ位置に 2 本入らないようにする（REC-09）。
        # 別のキー（冪等キー）で同じ位置に送られたときに 409 を返す根拠にもなる
        UniqueConstraint(
            "conversation_id", "position", name="uq_recordings_conversation_id_position"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)

    # ondelete="CASCADE": 会話を消すと、その録音の記録も DB が消す。
    # index=True: 「この会話の録音を全部出す」が主な使い方
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        index=True,
    )

    # 何本目か（1 から始まる）。会話の recording_count までの値を取る（REC-33）
    position: Mapped[int] = mapped_column(Integer)

    # ストレージ上のキー（REC-11）。音声そのものは DB に入れない（AUD-01 と同じ）
    audio_key: Mapped[str] = mapped_column(String(1024))

    # 保存したときに中身から判定した種類（AUD-09）。取得の応答で Content-Type に使う
    content_type: Mapped[str] = mapped_column(String(64))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        """デバッグ時に中身が分かる表示にする。"""
        return (
            f"<Recording id={self.id} conversation_id={self.conversation_id} "
            f"position={self.position}>"
        )
