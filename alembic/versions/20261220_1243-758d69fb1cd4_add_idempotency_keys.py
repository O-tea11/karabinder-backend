"""add idempotency keys

Revision ID: 758d69fb1cd4
Revises: 9d6cecc5ed80
Create Date: 2026-12-20 12:43:36.796358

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
revision: str = '758d69fb1cd4'
down_revision: str | Sequence[str] | None = '9d6cecc5ed80'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """スキーマを変更する。"""
    # 再送の判定に使うキー（IDEM-06）。
    # 生成結果を目で確認した: (owner_id, key) の一意制約、
    # owner_id は users.id への ON DELETE CASCADE つき外部キーとインデックス、
    # 完了を表す列（resource_kind・resource_id・response_status・completed_at）は NULL 可
    op.create_table('idempotency_keys',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('owner_id', sa.Integer(), nullable=False),
    sa.Column('key', sa.String(length=36), nullable=False),
    sa.Column('method', sa.String(length=10), nullable=False),
    sa.Column('path', sa.String(length=1024), nullable=False),
    sa.Column('request_hash', sa.String(length=64), nullable=False),
    sa.Column('resource_kind', sa.String(length=32), nullable=True),
    sa.Column('resource_id', sa.Integer(), nullable=True),
    sa.Column('response_status', sa.Integer(), nullable=True),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['owner_id'], ['users.id'], name=op.f('fk_idempotency_keys_owner_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_idempotency_keys')),
    sa.UniqueConstraint('owner_id', 'key', name='uq_idempotency_keys_owner_id_key')
    )
    op.create_index(op.f('ix_idempotency_keys_owner_id'), 'idempotency_keys', ['owner_id'], unique=False)
    # created_at にインデックスを張っていない理由:
    #   この列で絞り込むのは後片付け（30 日より古い行の削除。IDEM-22）だけで、
    #   1 日に 1 回程度しか走らない。行が増えて遅くなったら足す


def downgrade() -> None:
    """スキーマの変更を取り消す。

    消しても困らない理由:
        このテーブルは「もう処理した操作」の記録で、アプリのデータではない。
        消すと再送の判定ができなくなるだけで、名刺や会話は残る。
    """
    op.drop_index(op.f('ix_idempotency_keys_owner_id'), table_name='idempotency_keys')
    op.drop_table('idempotency_keys')
    # ### end Alembic commands ###
