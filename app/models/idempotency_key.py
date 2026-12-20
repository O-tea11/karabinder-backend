"""再送の判定に使うキー（idempotency_keys テーブル）のモデル定義。

仕様は docs/specs/idempotency.md 第 3 章、理由は docs/28-idempotency.md。
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class IdempotencyKey(Base):
    """「この利用者がこのキーで送った登録」の 1 件（#68）。

    何のためにあるか:
        通信が切れると、端末は「登録できたのか」が分からない。そのまま送り直すと
        同じ名刺や会話が 2 件できる。端末が操作ごとに発行した UUID をここに記録し、
        同じキーで送られたら処理をやり直さずに初回の結果を返す。

    入力も応答も保存しない理由（IDEM-07・IDEM-08）:
        文字起こし・名刺画像・音声は、個人情報であり大きい。照合のためだけに
        もう 1 部持つと、消す場所が増え、容量も倍になる。
        入力は照合値（SHA-256）だけを持ち、応答は作られたものの ID から
        読み直す。

    completed_at が NULL の間は「処理中」:
        行を作ってから処理を始めるので、同時に同じキーが来たときは
        2 件目が「処理中」を見て 409 を返せる（IDEM-09・IDEM-15）。
    """

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        # キーの単位は (ログイン中のユーザー, キー)（IDEM-06）。
        # 別のユーザーが同じ UUID を使っても、互いの登録に影響しない。
        # この一意制約が「同時に来た 2 件のうち 1 件だけを通す」仕掛けにもなる
        # （INSERT ... ON CONFLICT DO NOTHING。IDEM-15）
        UniqueConstraint("owner_id", "key", name="uq_idempotency_keys_owner_id_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)

    # 持ち主。ondelete="CASCADE": ユーザーを消すと、そのキーも DB が消す
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
    )

    # 端末が発行した UUID。文字列のまま持つ理由:
    #   DB の uuid 型にすると、形の違う値が入らない代わりに、
    #   「形が違う」ことを API の層で 422 として扱えなくなる（DB のエラーになる）。
    #   形の確認は受け取ったところで行い（IDEM-10）、ここでは記録に徹する。
    key: Mapped[str] = mapped_column(String(36))

    # どの操作かの照合に使う 3 つ（IDEM-11）
    method: Mapped[str] = mapped_column(String(10))
    path: Mapped[str] = mapped_column(String(1024))
    request_hash: Mapped[str] = mapped_column(String(64))

    # 初回に作られたもの。処理中は NULL
    resource_kind: Mapped[str | None] = mapped_column(String(32), default=None)
    resource_id: Mapped[int | None] = mapped_column(Integer, default=None)
    response_status: Mapped[int | None] = mapped_column(Integer, default=None)
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        default=None,
    )

    # 受け付けた日時。保持期間（30 日。IDEM-20）はこの値から数える
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        """デバッグ時に中身が分かる表示にする。"""
        return (
            f"<IdempotencyKey owner_id={self.owner_id} key={self.key} "
            f"{self.method} {self.path} completed={self.completed_at is not None}>"
        )
