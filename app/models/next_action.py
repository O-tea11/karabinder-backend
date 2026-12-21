"""次のアクション（next_actions テーブル）のモデル定義。

仕様は docs/specs/next-actions.md 第 2 章、理由は docs/32-next-actions.md。
"""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.conversation import Conversation

# 内容の上限（NACT-05）。スキーマ（app/schemas/next_action.py）と揃える
CONTENT_MAX_LENGTH = 200


class NextAction(Base):
    """会話にひもづく次のアクション 1 件（#73）。「金曜までに資料を送る」など。

    持ち主の列（owner_id）を持たない理由（NACT-01）:
        アクションは必ず 1 つの会話に付き、会話が持ち主を持っている（PART-06）。
        行に owner_id を写すと、「会話の持ち主」と「アクションの持ち主」が
        食い違う状態を作れてしまう。持ち主は会話をたどって決める
        （録音の recordings と同じ考え方）。

    完了を真偽値ではなく日時（completed_at）で持つ理由:
        「完了したか」は NULL かどうかで分かり、「いつ完了したか」も残る。
        完了済みの一覧を新しい順に並べる（NACT-10）のにも使う。
    """

    __tablename__ = "next_actions"

    id: Mapped[int] = mapped_column(primary_key=True)

    # ondelete="CASCADE": 会話記録を消すと、そのアクションも DB が消す（NACT-02）。
    # index=True: 会話ごとの一覧と、会話をたどった持ち主での絞り込みに使う
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        index=True,
    )

    content: Mapped[str] = mapped_column(String(CONTENT_MAX_LENGTH))

    # 期限は日付だけ（NACT-04）。時刻も時差も持たないので、端末の時差で日がずれない
    due_date: Mapped[date | None] = mapped_column(Date, default=None)

    # 完了にした日時。NULL は未完了
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    # 会話をまたいだ一覧（NACT-09）で、元の会話の手がかりを返すために読む。
    # lazy="raise" にして、読み込みの指定（contains_eager など）を忘れた呼び出しを
    # 黙った N+1 ではなく例外にする（NACT-11）
    conversation: Mapped[Conversation] = relationship(lazy="raise")

    @property
    def completed(self) -> bool:
        """完了しているか（completed_at が NULL でないか）。スキーマが from_attributes で読む。"""
        return self.completed_at is not None

    def __repr__(self) -> str:
        """デバッグ時に中身が分かる表示にする。"""
        return (
            f"<NextAction id={self.id} conversation_id={self.conversation_id} "
            f"completed={self.completed}>"
        )
