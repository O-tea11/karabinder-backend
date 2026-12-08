"""rename image_url to image_key in cards

Revision ID: abe63531d2fe
Revises: e68364636414
Create Date: 2026-12-08 14:53:26.537484

upgrade()   : このマイグレーションを適用したときに実行される（alembic upgrade head）
downgrade() : 1 つ前の状態に戻すときに実行される（alembic downgrade -1）

downgrade を必ず書く理由:
    適用した変更を取り消せないと、問題が起きたときに DB を作り直すしかなくなる。
    autogenerate は upgrade と対になる downgrade を自動で生成する。

このマイグレーションは autogenerate を使わずに手で書いた:
    autogenerate は列の名前の変更を「古い列の削除 + 新しい列の追加」として検出し、
    値が消えるマイグレーションを作ってしまう（AGENTS.md）。
    名前を変えるときは alter_column の new_column_name を使う。

既存の値を NULL にしてから名前を変える（docs/specs/card-image.md IMG-01）:
    これまでの image_url は利用者が自由に入力した文字列で、このアプリの
    ストレージを指していない。image_key（ストレージ上のキー）として残すと、
    GET /cards/{id}/image がその文字列をキーとしてストレージを探しに行ってしまう。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op



# revision identifiers, used by Alembic.
revision: str = 'abe63531d2fe'
down_revision: str | Sequence[str] | None = 'e68364636414'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """スキーマを変更する。"""
    op.execute("UPDATE cards SET image_url = NULL")
    op.alter_column("cards", "image_url", new_column_name="image_key")


def downgrade() -> None:
    """スキーマの変更を取り消す。

    名前を戻すだけで、upgrade で NULL にした値は戻らない。
    """
    op.alter_column("cards", "image_key", new_column_name="image_url")
