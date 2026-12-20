"""add note to conversations

Revision ID: 8eeaab456068
Revises: 758d69fb1cd4
Create Date: 2026-12-20 13:31:56.933697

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
revision: str = '8eeaab456068'
down_revision: str | Sequence[str] | None = '758d69fb1cd4'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """スキーマを変更する。"""
    # 会話ごとのメモ（REC-01）。
    # 生成結果を目で確認した: NULL 可の text 列を足すだけで、既存の行には NULL が入る
    # （既定値を付けていないので、書き換えも要らない）
    op.add_column('conversations', sa.Column('note', sa.Text(), nullable=True))


def downgrade() -> None:
    """スキーマの変更を取り消す。

    戻すと、書かれていたメモは失われる（列ごと消えるため）。
    """
    op.drop_column('conversations', 'note')

