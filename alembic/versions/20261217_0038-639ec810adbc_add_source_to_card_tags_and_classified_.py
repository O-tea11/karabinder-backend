"""add source to card_tags and classified_at to conversations

Revision ID: 639ec810adbc
Revises: 17611a87fb44
Create Date: 2026-12-17 00:38:34.390252

upgrade()   : このマイグレーションを適用したときに実行される（alembic upgrade head）
downgrade() : 1 つ前の状態に戻すときに実行される（alembic downgrade -1）

downgrade を必ず書く理由:
    適用した変更を取り消せないと、問題が起きたときに DB を作り直すしかなくなる。
    autogenerate は upgrade と対になる downgrade を自動で生成する。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op



# revision identifiers, used by Alembic.
revision: str = '639ec810adbc'
down_revision: str | Sequence[str] | None = '17611a87fb44'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """スキーマを変更する。"""
    # source を足す（ATG-10）。
    #
    # server_default='manual' と nullable=False を同時に指定している理由:
    #   既存の行（#28 までに人が付けたタグ）を manual として埋めるため（ATG-13）。
    #   既定値が無いまま NOT NULL の列を足すと、既存の行に入れる値が無く失敗する
    op.add_column(
        "card_tags",
        sa.Column("source", sa.String(length=10), server_default="manual", nullable=False),
    )

    # CHECK 制約は手で書いている（ATG-14）。
    #
    # autogenerate が生成しない:
    #   Alembic の自動生成は CheckConstraint を検出しないため、
    #   モデルに書いただけでは DB に作られない（alembic check も差分として出さない）。
    #   生成結果を目で確認する決まり（AGENTS.md）が効いた箇所
    #
    # 名前に "source" だけを渡す理由:
    #   Alembic も app/db/base.py の命名規則（ck_%(table_name)s_%(constraint_name)s）を
    #   適用するので、これで DB 上は ck_card_tags_source になる。
    #   最初に "ck_card_tags_source" と書いたところ、規則が前に付いて
    #   ck_card_tags_ck_card_tags_source という名前で作られていた（実際に確認した）
    op.create_check_constraint(
        "source",
        "card_tags",
        "source IN ('manual', 'auto')",
    )

    # 推定を 1 度だけにするための記録（ATG-15）
    op.add_column(
        "conversations",
        sa.Column("classified_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """スキーマの変更を取り消す。"""
    op.drop_column("conversations", "classified_at")
    # 制約は列と一緒に消えるが、消す順番を明示しておく
    # （列だけ残して制約を外したい場合に、この行だけを使えるようにするため）
    op.drop_constraint("source", "card_tags", type_="check")
    op.drop_column("card_tags", "source")
