"""チーム（teams）と、チームの所属（team_members）のモデル定義。

仕様は docs/specs/team-sharing.md 第 2 章、理由は docs/32-team-sharing.md。
"""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.user import User

# チーム名の上限（TEAM-05）。スキーマ（app/schemas/team.py）と揃える
TEAM_NAME_MAX_LENGTH = 100

ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"


class Team(Base):
    """社内で会話を共有する単位（#74）。

    チームの行に管理者を持たせない理由:
        「だれがどの役割か」は所属（team_members.role）に 1 か所だけ持つ。
        チームにも admin_id を持つと、2 か所が食い違う状態を作れてしまう。
    """

    __tablename__ = "teams"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(TEAM_NAME_MAX_LENGTH))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )


class TeamMember(Base):
    """ユーザーのチームへの所属 1 件。

    user_id を一意にする理由（TEAM-02）:
        1 人が入れるチームを 1 つにする。「どのチームに共有するか」を選ばずに済み、
        共有範囲が「自分のみ」「社内チーム」の 2 択で足りる。
        アプリの確認（入っていなければ作る）だけだと、同時に 2 回作られたときに
        両方が「まだ入っていない」を読む。一意制約なら DB が必ず片方を断る。
    """

    __tablename__ = "team_members"
    __table_args__ = (
        # 名前の付け方は app/models/tag.py の CardTag.source と同じ（命名規則が前に付く）
        CheckConstraint("role IN ('admin', 'member')", name="role"),
    )

    # ondelete="CASCADE": チームを消すと、所属もすべて DB が消す（TEAM-10）
    team_id: Mapped[int] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"),
        primary_key=True,
    )

    # unique=True: 1 人 1 チーム（TEAM-02）。チームの中の検索（主キーの先頭が team_id）とは
    # 別に「この人はどのチームか」を引くための索引も兼ねる
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        unique=True,
    )

    role: Mapped[str] = mapped_column(String(16))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )

    # メンバーの一覧でメールアドレスを返すために読む（TeamMemberRead）
    user: Mapped[User] = relationship(lazy="joined")

    def __repr__(self) -> str:
        """デバッグ時に中身が分かる表示にする。"""
        return f"<TeamMember team_id={self.team_id} user_id={self.user_id} role={self.role}>"
