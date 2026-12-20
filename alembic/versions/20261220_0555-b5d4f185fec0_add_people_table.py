"""add people table

Revision ID: b5d4f185fec0
Revises: b49d754c4676
Create Date: 2026-12-20 05:55:47.414034

upgrade()   : このマイグレーションを適用したときに実行される（alembic upgrade head）
downgrade() : 1 つ前の状態に戻すときに実行される（alembic downgrade -1）

downgrade を必ず書く理由:
    適用した変更を取り消せないと、問題が起きたときに DB を作り直すしかなくなる。
    autogenerate は upgrade と対になる downgrade を自動で生成する。

自動生成の結果を書き直している理由（docs/specs/people.md PSN-15）:
    autogenerate は cards.person_id を「NOT NULL の列」として一気に足そうとする。
    既に名刺が 1 枚でもあると、埋める値が無いためその場で失敗する。
    「NULL 可で足す → 既存の名刺ぶんの人物を作って埋める → NOT NULL にする」の
    3 段階に分ける（詳細は docs/26-people.md）。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b5d4f185fec0"
down_revision: str | Sequence[str] | None = "b49d754c4676"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """スキーマを変更する。"""
    # ---- 1. 人物のテーブルを作る（PSN-08〜PSN-10）----
    # 生成結果を目で確認した: 主キーは id、owner_id は users.id への
    # ON DELETE CASCADE つき外部キーとインデックス、氏名の列は持たない
    op.create_table(
        "people",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["users.id"],
            name=op.f("fk_people_owner_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_people")),
    )
    op.create_index(op.f("ix_people_owner_id"), "people", ["owner_id"], unique=False)

    # ---- 2. cards.person_id を NULL 可で足す ----
    op.add_column("cards", sa.Column("person_id", sa.Integer(), nullable=True))

    # ---- 3. 既存の名刺 1 枚につき人物を 1 人作って埋める（PSN-14）----
    #
    # 1 枚ずつ INSERT ... RETURNING して、その人物 ID でその名刺を更新する。
    # まとめて INSERT ... SELECT にしない理由:
    #   RETURNING が返す ID の並びが、SELECT の行の並びと対応する保証が無い。
    #   名刺と人物を 1 対 1 で結び付ける必要があるため、
    #   「どの名刺のために作った人物か」が確実に分かる書き方にする。
    #   既存の名刺はこの時点で多くても数千件なので、往復の回数は問題にならない。
    #
    # 名刺の側は person_id しか書き換えないので、名刺 ID・会話記録・メモ・
    # タグ・画像はそのまま残る（PSN-14）。
    bind = op.get_bind()
    cards = bind.execute(sa.text("SELECT id, owner_id FROM cards ORDER BY id")).all()
    for card_id, owner_id in cards:
        person_id = bind.execute(
            sa.text(
                "INSERT INTO people (owner_id, created_at) VALUES (:owner_id, now()) RETURNING id"
            ),
            {"owner_id": owner_id},
        ).scalar_one()
        bind.execute(
            sa.text("UPDATE cards SET person_id = :person_id WHERE id = :card_id"),
            {"person_id": person_id, "card_id": card_id},
        )

    # ---- 4. NOT NULL にし、外部キーとインデックスを張る（PSN-11）----
    op.alter_column("cards", "person_id", existing_type=sa.Integer(), nullable=False)
    op.create_index(op.f("ix_cards_person_id"), "cards", ["person_id"], unique=False)
    op.create_foreign_key(
        op.f("fk_cards_person_id_people"),
        "cards",
        "people",
        ["person_id"],
        ["id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    """スキーマの変更を取り消す（PSN-16）。

    people を先に落とすと cards.person_id の外部キーが残って落とせないため、
    cards 側の列を外してから people を落とす。
    """
    op.drop_constraint(op.f("fk_cards_person_id_people"), "cards", type_="foreignkey")
    op.drop_index(op.f("ix_cards_person_id"), table_name="cards")
    op.drop_column("cards", "person_id")
    op.drop_index(op.f("ix_people_owner_id"), table_name="people")
    op.drop_table("people")
