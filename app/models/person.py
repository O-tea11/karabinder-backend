"""人物（people テーブル）のモデル定義。仕様は docs/specs/people.md 第 3 章。"""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.card import Card


class Person(Base):
    """同じ人物としてまとめられた名刺の束を表す（PSN-01）。

    氏名の列を持たない理由（PSN-05・PSN-09）:
        氏名・会社・役職は名刺の側にある。人物にも氏名を持たせると、
        「名刺の氏名」と「人物の氏名」が食い違ったときにどちらが正かを
        決められない。人物は「どの名刺が同じ人か」という結び付きだけを持ち、
        表示に使う値は名刺（いちばん新しい 1 枚）から読む。

    updated_at を持たない理由:
        この行には書き換わる列が無い。所属が変わるのは cards.person_id の側で、
        人物の行そのものは作られて消えるだけ（PSN-10）。

    名刺 0 枚の人物は存在しない（PSN-06）:
        DB の制約では表せないため、所属を変える処理と名刺を消す処理が、
        空になった人物を同じトランザクションで消すことで保つ。
    """

    __tablename__ = "people"

    # 主キー。名刺の ID とは別の採番で、一度使った ID は再利用しない（PSN-07）。
    # PostgreSQL の identity 列は、削除された行の ID を詰め直さないため
    id: Mapped[int] = mapped_column(primary_key=True)

    # 持ち主。考え方は Card.owner_id と同じ（app/models/card.py）。
    # ondelete="CASCADE": ユーザーを消すと、その人物も DB が消す（PSN-13）。
    # index=True: 人物は必ず持ち主で絞り込んで読むため
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
    )

    # 作成日時。DB の時計を正とする理由は Card と同じ（app/models/card.py）
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )

    # この人物に属する名刺（PSN-21）。
    #
    # 文字列で書いているのは、Card がこのファイルを import するため
    # （実体で書くと循環 import になる。SQLAlchemy は文字列を後から解決する）。
    #
    # order_by: 撮影日時の降順。撮影日時が無い名刺は登録日時で代用する
    #   （coalesce は「最初に NULL でない値」を返す SQL の関数）。
    #   同じ日時のときは id の降順で確定させる。指定しないと並び順が
    #   DB の都合になり、実行ごとに変わりうる。
    #
    # cascade を "all, delete-orphan" にしない理由:
    #   人物から名刺を消したいことは無い。空になった人物を消すときは、
    #   先に名刺を別の人物へ移してある（PSN-35）。ここで delete-orphan を
    #   付けると、person.cards から外した名刺が消えてしまう。
    #
    # passive_deletes=True: 人物を消したときの名刺の削除は DB の
    #   ON DELETE CASCADE に任せる。これが無いと SQLAlchemy が名刺を
    #   全件 SELECT してから 1 行ずつ DELETE を発行する
    cards: Mapped[list["Card"]] = relationship(
        back_populates="person",
        passive_deletes=True,
        order_by=("desc(func.coalesce(Card.captured_at, Card.created_at)), desc(Card.id)"),
    )

    def __repr__(self) -> str:
        """デバッグ時に中身が分かるようにする。"""
        return f"Person(id={self.id!r}, owner_id={self.owner_id!r})"
