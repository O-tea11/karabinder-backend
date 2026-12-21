"""add processing steps

Revision ID: 528fac22f3d1
Revises: ed941ec73e99
Create Date: 2026-12-21 00:01:11.401722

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
revision: str = '528fac22f3d1'
down_revision: str | Sequence[str] | None = 'ed941ec73e99'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """スキーマを変更する。"""
    # AI 処理の工程の状態（PROC-03）。
    # 生成結果を目で確認した: 主キーは (conversation_id, step)、
    # conversation_id は conversations.id への ON DELETE CASCADE つき外部キー
    op.create_table('processing_steps',
    sa.Column('conversation_id', sa.Integer(), nullable=False),
    sa.Column('step', sa.String(length=20), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('attempt', sa.Integer(), nullable=False),
    sa.Column('job_id', sa.String(length=64), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['conversation_id'], ['conversations.id'], name=op.f('fk_processing_steps_conversation_id_conversations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('conversation_id', 'step', name=op.f('pk_processing_steps'))
    )



def downgrade() -> None:
    """スキーマの変更を取り消す。

    消しても困らない理由:
        工程の状態は「どこまで進んだか」の記録で、結果そのもの
        （文字起こし・要約）は会話の列に入っている。消すと進捗が
        分からなくなるだけで、作った結果は残る。
    """
    # AI 処理の工程の状態（PROC-03）。
    # 生成結果を目で確認した: 主キーは (conversation_id, step)、
    # conversation_id は conversations.id への ON DELETE CASCADE つき外部キー
    op.drop_table('processing_steps')

