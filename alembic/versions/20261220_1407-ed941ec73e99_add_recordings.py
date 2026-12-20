"""add recordings

Revision ID: ed941ec73e99
Revises: 8eeaab456068
Create Date: 2026-12-20 14:07:23.003814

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
revision: str = 'ed941ec73e99'
down_revision: str | Sequence[str] | None = '8eeaab456068'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """スキーマを変更する。"""
    # 会話の録音（REC-09〜REC-12）。
    # 生成結果を目で確認した: (conversation_id, position) の一意制約、
    # conversation_id は conversations.id への ON DELETE CASCADE つき外部キーと
    # インデックス、recording_count は既定 0 の NOT NULL（既存の会話は旧方式になる）
    op.create_table('recordings',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('conversation_id', sa.Integer(), nullable=False),
    sa.Column('position', sa.Integer(), nullable=False),
    sa.Column('audio_key', sa.String(length=1024), nullable=False),
    sa.Column('content_type', sa.String(length=64), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['conversation_id'], ['conversations.id'], name=op.f('fk_recordings_conversation_id_conversations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_recordings')),
    sa.UniqueConstraint('conversation_id', 'position', name='uq_recordings_conversation_id_position')
    )
    op.create_index(op.f('ix_recordings_conversation_id'), 'recordings', ['conversation_id'], unique=False)
    op.add_column('conversations', sa.Column('recording_count', sa.Integer(), server_default='0', nullable=False))



def downgrade() -> None:
    """スキーマの変更を取り消す。

    戻すと、複数の録音を持っていた会話は録音を参照できなくなる
    （ストレージ上の音声は残るが、どの会話のものか分からなくなる）。
    旧方式（conversations.audio_key）の録音は影響を受けない。
    """
    # 会話の録音（REC-09〜REC-12）。
    # 生成結果を目で確認した: (conversation_id, position) の一意制約、
    # conversation_id は conversations.id への ON DELETE CASCADE つき外部キーと
    # インデックス、recording_count は既定 0 の NOT NULL（既存の会話は旧方式になる）
    op.drop_column('conversations', 'recording_count')
    op.drop_index(op.f('ix_recordings_conversation_id'), table_name='recordings')
    op.drop_table('recordings')

