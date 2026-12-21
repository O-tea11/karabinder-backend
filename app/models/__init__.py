"""SQLAlchemy のモデル = データベースのテーブル定義。

1 ファイル 1 テーブルを基本とする(card.py, conversation.py, note.py ...)。
クラス名は単数形のパスカルケース(Card)、テーブル名は複数形のスネークケース(cards)。
1 行 = 1 件を表すクラスなので単数形にしている。

schemas/ との違い:
- models = DB の都合で決まる形。外部キー、インデックス、制約を持つ
- schemas = API の都合で決まる形。クライアントに見せたい項目だけを持つ

両者を同じクラスで兼用すると、DB に持っているが返したくない項目
(内部 ID、画像の内部パスなど)が API から漏れる。分けることで
「schemas に書いていない項目は返らない」状態を保証できる。

なお Alembic の自動マイグレーション生成(autogenerate)は、ここに定義された
モデルを読んで差分を検出する。新しいモデルを作ったら、Alembic から見えるよう
このファイルで import する必要がある。
"""

from app.db.base import Base
from app.models.card import Card
from app.models.conversation import Conversation
from app.models.conversation_participant import ConversationParticipant
from app.models.idempotency_key import IdempotencyKey
from app.models.next_action import NextAction
from app.models.note import Note
from app.models.pain_point import PainPoint
from app.models.pain_point_cluster import PainPointCluster
from app.models.person import Person
from app.models.processing_step import ProcessingStep
from app.models.recording import Recording
from app.models.tag import CardTag, ConversationTag, Tag
from app.models.team import Team, TeamMember
from app.models.user import User

# __all__ は「from app.models import * で何を公開するか」の指定。
# ここに書いておくことで、import が使われていないように見えても
# Lint（Ruff の F401: 未使用の import）に消されない。
#
# なぜ import する必要があるのか:
#   Alembic は Base.metadata を見て「コードにあるテーブル」を把握する。
#   モデルのクラスは import されて初めて Base に登録されるため、
#   どこからも import されていないモデルは Alembic に見えず、
#   マイグレーションを生成しても「テーブルを削除する」差分が出てしまう。
__all__ = [
    "Base",
    "Card",
    "CardTag",
    "Conversation",
    "ConversationParticipant",
    "ConversationTag",
    "IdempotencyKey",
    "NextAction",
    "Note",
    "PainPoint",
    "PainPointCluster",
    "Person",
    "ProcessingStep",
    "Recording",
    "Tag",
    "Team",
    "TeamMember",
    "User",
]
