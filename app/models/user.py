"""ユーザー（users テーブル）のモデル定義。仕様は docs/specs/auth.md §3。"""

from datetime import datetime

from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class User(Base):
    """アプリにログインする利用者 1 人を表す。

    パスワードそのものは持たない:
        保存するのは Argon2id でハッシュ化した値（hashed_password）だけ。
        DB が漏れても元のパスワードには戻せない（docs/06-auth.md §3）。
        列の名前も password ではなく hashed_password にして、
        平文を入れる場所ではないことが名前から分かるようにしている。
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)

    # ログインに使うメールアドレス。必ず小文字にそろえた値を入れる（AUTH-01）。
    #
    # unique=True と index=True を同時に指定すると、一意インデックス
    # ix_users_email が 1 つだけ作られる（制約とインデックスを別々に作らない）。
    # 同じアドレスの二重登録は、アプリ側の確認ではなくこの制約で防ぐ。
    # 同時に 2 件の登録が来ても、DB が必ず片方を拒否するため（docs/06-auth.md §8）
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)

    # Argon2id の PHC 文字列（$argon2id$v=19$m=65536,t=3,p=4$...）。100 文字程度
    hashed_password: Mapped[str] = mapped_column(String(255))

    # 作成・更新日時。考え方は Card と同じ（app/models/card.py）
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
        """デバッグ用の表示。ハッシュはログに出さない（AUTH-20）。"""
        return f"User(id={self.id!r}, email={self.email!r})"
