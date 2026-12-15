"""タグ（tags テーブル）と、名刺とタグのつながり（card_tags テーブル）のモデル定義。

仕様は docs/specs/tags.md §2、理由は docs/17-card-tags.md。

多対多を中間テーブルで表す理由:
    1 枚の名刺に何個もタグが付き、1 つのタグが何枚もの名刺に付く。
    名刺の行に tag_id を置くとタグを 1 つしか付けられず、タグの行に card_id を
    置くと名刺 1 枚にしか付けられない。「この名刺にこのタグが付いている」という
    つながりそのものを 1 行にするテーブル（card_tags）を間に置く。

手動と自動を区別する列が無い理由:
    区別が要るのは、会話からタグを自動で付ける #29 から。#28 の時点では
    誰も使わない列になるので、#29 でマイグレーションを足す（docs/17-card-tags.md §9）。
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

# タグの名前の上限（TAG-08）。API の検証（app/schemas/tag.py）と揃える。
# 揃えていないと、API の検証は通るのに INSERT で失敗して 500 になる
TAG_NAME_MAX_LENGTH = 50


class Tag(Base):
    """ユーザーが名刺の分類に使うタグ 1 つ。"""

    __tablename__ = "tags"

    # 同じユーザーの中で同じ名前を 1 つだけにする（TAG-02）。
    # 「展示会A」が 2 つあると、絞り込んだときに半分の名刺しか出てこない。
    # アプリ側で「もうあるか」を確かめるだけでは、同時に 2 つのリクエストが来たときに
    # 重複が入りうる。DB の制約で防ぎ、INSERT ... ON CONFLICT の対象にもする（TAG-15）
    __table_args__ = (UniqueConstraint("owner_id", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)

    # 持ち主（TAG-01）。タグはユーザーごとに持つ。
    # 全員で共有すると、他の人がどんなタグを使っているかが一覧から見えてしまう。
    #
    # ondelete="CASCADE": ユーザーを消すとタグも DB が消す（TAG-03。名刺と同じ）。
    # index=True を付けていない理由: 上の一意制約が (owner_id, name) のインデックスを作り、
    #   先頭の owner_id だけでの絞り込み（GET /tags）にもそのまま使える
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))

    # タグの名前。NFKC で正規化した後の値を入れる（TAG-07。正規化は app/schemas/tag.py）
    name: Mapped[str] = mapped_column(String(TAG_NAME_MAX_LENGTH))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        """デバッグ時に中身が分かる表示にする。"""
        return f"<Tag id={self.id} owner_id={self.owner_id} name={self.name!r}>"


class CardTag(Base):
    """「この名刺にこのタグが付いている」という 1 つのつながり（中間テーブル）。

    id の列を作らず、(card_id, tag_id) の組を主キーにする理由（TAG-04）:
        主キーは重複できないので、同じ名刺に同じタグが 2 回付くことを DB が防ぐ。

    モデルにしている理由（Table() だけで済ませない理由）:
        Alembic とテストから行を数えたり、INSERT ... ON CONFLICT の対象にしたりするため。
        名刺からは Card.tags（secondary="card_tags"）で、間を飛ばしてタグを読む。
    """

    __tablename__ = "card_tags"

    # ondelete="CASCADE": 名刺を消すと、その名刺へのタグの付与も DB が消す（TAG-05）。
    # タグそのものは tags の行なので残る
    card_id: Mapped[int] = mapped_column(
        ForeignKey("cards.id", ondelete="CASCADE"),
        primary_key=True,
    )

    # index=True を付ける理由:
    #   主キーのインデックスは (card_id, tag_id) の順で、先頭が card_id。
    #   「この名刺のタグ」は主キーで探せるが、「このタグが付いた名刺」
    #   （GET /cards?tag=）は tag_id から探すので、別にインデックスが要る
    tag_id: Mapped[int] = mapped_column(
        ForeignKey("tags.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )

    # タグを付けた日時。並び順には使わないが、「いつ付けたか」を後から確かめられるようにする
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        """デバッグ時に中身が分かる表示にする。"""
        return f"<CardTag card_id={self.card_id} tag_id={self.tag_id}>"
