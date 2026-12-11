"""rename audio_url to audio_key in conversations

Revision ID: 70c6d517138a
Revises: f7224b3f0939
Create Date: 2026-12-11 00:43:46.681489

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
revision: str = '70c6d517138a'
down_revision: str | Sequence[str] | None = 'f7224b3f0939'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """スキーマを変更する。

    手で書いている理由（autogenerate を使わない）:
        autogenerate は列の改名を「古い列を削除」+「新しい列を追加」に
        変換する。それを適用すると、入っていた値が消える
        （AGENTS.md の「生成結果を目で確認する」が効く場面）。
        alter_column の new_column_name なら、値を保ったまま名前だけ変わる。

    なぜ改名するのか:
        この列に入るのはストレージ上のキー（例: conversations/42/audio）で、
        URL ではない。名刺画像が #19 で image_url から image_key に
        改名されたのと同じ理由で、名前と中身を合わせる。
    """
    op.alter_column("conversations", "audio_url", new_column_name="audio_key")


def downgrade() -> None:
    """スキーマの変更を取り消す。名前を戻すだけなので、値は失われない。"""
    op.alter_column("conversations", "audio_key", new_column_name="audio_url")
