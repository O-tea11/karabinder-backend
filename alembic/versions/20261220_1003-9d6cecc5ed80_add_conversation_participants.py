"""add conversation participants

Revision ID: 9d6cecc5ed80
Revises: b5d4f185fec0
Create Date: 2026-12-20 10:03:45.232202

upgrade()   : このマイグレーションを適用したときに実行される（alembic upgrade head）
downgrade() : 1 つ前の状態に戻すときに実行される（alembic downgrade -1）

downgrade を必ず書く理由:
    適用した変更を取り消せないと、問題が起きたときに DB を作り直すしかなくなる。
    autogenerate は upgrade と対になる downgrade を自動で生成する。

自動生成の結果を書き直している理由（docs/specs/conversation-participants.md PART-09）:
    autogenerate は次の 2 つを「列の付け替え」としか見ないため、そのままでは
    既存のデータが失われる。
      - conversations.owner_id を NOT NULL の列として一気に足す
        → 既に会話が 1 件でもあると、埋める値が無いためその場で失敗する。
      - conversations.card_id をそのまま落とす
        → 「どの名刺が参加していたか」が消える。
    「NULL 可で足す → 名刺から持ち主と参加者を写す → NOT NULL にして card_id を落とす」
    の順に分ける（people.md PSN-15 と同じ考え方。詳細は docs/27-conversation-participants.md）。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9d6cecc5ed80"
down_revision: str | Sequence[str] | None = "b5d4f185fec0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """スキーマを変更する。"""
    # ---- 1. 参加者のテーブルを作る（PART-01〜PART-03）----
    # 生成結果を目で確認した: 主キーは (conversation_id, card_id)、
    # 外部キーは両方 ON DELETE CASCADE、card_id にインデックス
    op.create_table(
        "conversation_participants",
        sa.Column("conversation_id", sa.Integer(), nullable=False),
        sa.Column("card_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["card_id"],
            ["cards.id"],
            name=op.f("fk_conversation_participants_card_id_cards"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name=op.f("fk_conversation_participants_conversation_id_conversations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "conversation_id", "card_id", name=op.f("pk_conversation_participants")
        ),
    )
    op.create_index(
        op.f("ix_conversation_participants_card_id"),
        "conversation_participants",
        ["card_id"],
        unique=False,
    )

    # ---- 2. 既存の会話を参加者の表に写す（PART-09 の 3）----
    # 会話 1 件につき、今ひもづいている名刺 1 枚を参加者として入れる。
    # 会話の id は触らないので、録音・文字起こし・要約・メモ・タグ・課題は
    # そのまま残る（PART-10）
    op.execute(
        sa.text(
            "INSERT INTO conversation_participants (conversation_id, card_id, created_at) "
            "SELECT id, card_id, now() FROM conversations"
        )
    )

    # ---- 3. owner_id を NULL 可で足し、名刺の持ち主で埋めてから NOT NULL にする ----
    # まとめて 1 文の UPDATE にできる理由（people.md の移行と違う点）:
    #   人物のときは「名刺 1 枚につき人物を 1 人作る」ため、
    #   作った行の id を 1 件ずつ受け取る必要があった。
    #   ここで入れるのは既にある users.id なので、結合して一度に埋められる。
    op.add_column("conversations", sa.Column("owner_id", sa.Integer(), nullable=True))
    op.execute(
        sa.text(
            "UPDATE conversations SET owner_id = cards.owner_id "
            "FROM cards WHERE cards.id = conversations.card_id"
        )
    )
    op.alter_column("conversations", "owner_id", existing_type=sa.Integer(), nullable=False)
    op.create_index(op.f("ix_conversations_owner_id"), "conversations", ["owner_id"], unique=False)
    op.create_foreign_key(
        op.f("fk_conversations_owner_id_users"),
        "conversations",
        "users",
        ["owner_id"],
        ["id"],
        ondelete="CASCADE",
    )

    # ---- 4. card_id を落とす（PART-05）----
    # 外部キーとインデックスは列と一緒に落ちるが、明示して順番を見えるようにする
    op.drop_constraint(op.f("fk_conversations_card_id_cards"), "conversations", type_="foreignkey")
    op.drop_index(op.f("ix_conversations_card_id"), table_name="conversations")
    op.drop_column("conversations", "card_id")


def downgrade() -> None:
    """スキーマの変更を取り消す（PART-11）。

    参加者が 0 人の会話を先に削除する理由:
        戻したあとの形（conversations.card_id が NOT NULL）では、
        参加者のいない会話を表せない。この仕様を適用したあとに作られた
        未割当の会話だけが対象になる。
    """
    op.execute(
        sa.text(
            "DELETE FROM conversations WHERE id NOT IN "
            "(SELECT conversation_id FROM conversation_participants)"
        )
    )

    # 参加者のうちいちばん小さい名刺 ID を card_id に戻す（PART-11）。
    # 複数人の会話は、戻すと 1 人ぶんの記録になる（元の形で表せないため）
    op.add_column("conversations", sa.Column("card_id", sa.INTEGER(), nullable=True))
    op.execute(
        sa.text(
            "UPDATE conversations SET card_id = ("
            "SELECT min(card_id) FROM conversation_participants "
            "WHERE conversation_participants.conversation_id = conversations.id)"
        )
    )
    op.alter_column("conversations", "card_id", existing_type=sa.INTEGER(), nullable=False)
    op.create_index(op.f("ix_conversations_card_id"), "conversations", ["card_id"], unique=False)
    op.create_foreign_key(
        op.f("fk_conversations_card_id_cards"),
        "conversations",
        "cards",
        ["card_id"],
        ["id"],
        ondelete="CASCADE",
    )

    op.drop_constraint(op.f("fk_conversations_owner_id_users"), "conversations", type_="foreignkey")
    op.drop_index(op.f("ix_conversations_owner_id"), table_name="conversations")
    op.drop_column("conversations", "owner_id")

    op.drop_index(
        op.f("ix_conversation_participants_card_id"), table_name="conversation_participants"
    )
    op.drop_table("conversation_participants")
