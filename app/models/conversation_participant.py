"""会話の参加者（conversation_participants テーブル）のモデル定義。

仕様は docs/specs/conversation-participants.md 第 2 章、
理由は docs/27-conversation-participants.md。
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ConversationParticipant(Base):
    """「この会話にこの名刺の相手が参加していた」という 1 つのつながり（#67）。

    会話と名刺を 1 対多（conversations.card_id）から多対多に変えた理由（PART-05）:
        1 回の会話に複数人が参加することがある（名刺交換が 2 枚以上）。
        card_id を残したまま参加者の表を足すと、「1 人目の名刺」だけが
        2 か所（conversations.card_id と conversation_participants）に書かれ、
        片方だけを直したときに食い違う。

    会話の実体を複製しない（PART-14）:
        参加者が 2 人でも、会話・録音・文字起こし・要約は 1 組だけ。
        この表が増えるだけなので、参加者を入れ替えても録音は増えない。

    「会話当時の名刺」を記録する（#67 の提案）:
        同じ人物の名刺が複数あっても（転職・部署異動。docs/specs/people.md）、
        参加者として記録するのはそのとき交換した名刺そのものとする。
        人物をまとめただけでは、他の名刺は参加者にならない。
    """

    __tablename__ = "conversation_participants"

    # ondelete="CASCADE": 会話を消すと、参加関係も DB が消す（PART-02）
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        primary_key=True,
    )

    # ondelete="CASCADE": 名刺を消すと、その名刺の参加関係だけが消える（PART-02・PART-12）。
    #   会話そのものは残す（名刺を消しても「何を話したか」は消さない）。
    #
    # index=True: 「この名刺が参加する会話」を引くため（PART-03）。
    #   複合主キーの先頭は conversation_id なので、名刺の側からは探せない
    card_id: Mapped[int] = mapped_column(
        ForeignKey("cards.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )

    # 参加者に加えた日時。会話の日時（met_at）とは別で、
    # 「あとから参加者を足した」ことが分かるようにしておく
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        """デバッグ時に中身が分かる表示にする。"""
        return (
            f"<ConversationParticipant conversation_id={self.conversation_id} "
            f"card_id={self.card_id}>"
        )
