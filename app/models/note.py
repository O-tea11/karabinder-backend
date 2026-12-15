"""メモ（notes テーブル）のモデル定義。

このテーブルが表すもの:
    名刺 1 枚に対して、人が手で書いた短い覚え書き。
    例: 「来月の展示会で再会予定」「◯◯さんの紹介」

会話記録（conversations）と分けている理由:
    会話記録は「いつ会って、何を話したか」の記録で、met_at が必須。
    メモは会った場面にひもづかないものも書きたい
    （「紹介者は◯◯さん」「来月また連絡する」）。
    会話記録の項目にすると、どの会話に書くか決められない。

    また、メモは人が書き、会話記録の transcript / summary は
    Phase 5 以降に機械が埋める。更新する主体が違うものを
    同じ行に置くと、片方の処理がもう片方を壊す余地ができる。

owner_id を持たない理由:
    メモは必ず名刺にひもづく。持ち主は名刺をたどれば決まる
    （会話記録と同じ。docs/specs/conversations.md CONV-03）。
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.card import Card


class Note(Base):
    """名刺に書いた 1 件のメモ。"""

    __tablename__ = "notes"

    id: Mapped[int] = mapped_column(primary_key=True)

    # どの名刺のメモか。
    #
    # ondelete="CASCADE": 名刺を消すとメモも DB が消す（会話記録と同じ。NOTE-05）。
    # index=True: 「この名刺のメモを全部出す」が主な使い方なので、毎回この列で絞り込む
    card_id: Mapped[int] = mapped_column(
        ForeignKey("cards.id", ondelete="CASCADE"),
        index=True,
    )

    # メモの本文。必須。
    #
    # Text にしている理由:
    #   上限を決める理由が無い列は text にする（docs/10-phase4-conversations.md 1.5）。
    #   API 側では 10,000 文字を上限にしているが、これは
    #   「手で書くメモとして現実的な長さ」と「名刺の詳細の応答が
    #   大きくなりすぎないこと」のための制限で、DB の都合ではない。
    #   API の上限が DB より厳しい側にあるぶんには、INSERT が失敗して
    #   原因の分からない 500 になる心配がない。
    body: Mapped[str] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    card: Mapped[Card] = relationship(back_populates="notes")

    def __repr__(self) -> str:
        """デバッグ時に中身が分かる表示にする。"""
        return f"<Note id={self.id} card_id={self.card_id}>"
