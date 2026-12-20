"""タグ（tags テーブル）と、名刺とタグのつながり（card_tags テーブル）のモデル定義。

仕様は docs/specs/tags.md §2、理由は docs/17-card-tags.md。

多対多を中間テーブルで表す理由:
    1 枚の名刺に何個もタグが付き、1 つのタグが何枚もの名刺に付く。
    名刺の行に tag_id を置くとタグを 1 つしか付けられず、タグの行に card_id を
    置くと名刺 1 枚にしか付けられない。「この名刺にこのタグが付いている」という
    つながりそのものを 1 行にするテーブル（card_tags）を間に置く。

手動と自動の区別（#29）:
    card_tags.source に、その付与を人が付けたのか（manual）、
    会話の要約から自動で付けたのか（auto）を記録する（docs/specs/auto-tagging.md ATG-10）。
    「そのタグが自動か」ではなく「この名刺へのこの付与が自動か」を持つ理由は
    docs/19-auto-tagging.md §2。
"""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

# タグの名前の上限（TAG-08）。API の検証（app/schemas/tag.py）と揃える。
# 揃えていないと、API の検証は通るのに INSERT で失敗して 500 になる
TAG_NAME_MAX_LENGTH = 50

# タグの付与が、人の操作か自動の推定かを表す値（ATG-10）。
#
# 文字列にしている理由:
#   真偽値（is_auto）でも足りるが、後で「OCR から」「取り込みから」が増えたときに
#   列を足さずに値を増やせる。DB の CHECK 制約で綴りの誤りを防ぐ（ATG-14）。
TAG_SOURCE_MANUAL = "manual"
TAG_SOURCE_AUTO = "auto"
TAG_SOURCES = (TAG_SOURCE_MANUAL, TAG_SOURCE_AUTO)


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

    # source に入る値を 2 つに限る（ATG-14）。
    # アプリ側だけで見ていると、綴りの誤り（"auto " や "AUTO"）が入ったときに
    # 「自動で付けたタグ」の数え方が静かに狂う
    __table_args__ = (
        # name は "source" だけにする。
        # app/db/base.py の命名規則（ck_%(table_name)s_%(constraint_name)s）が
        # 前に付くので、DB では ck_card_tags_source になる。
        # ここに "ck_card_tags_source" と書くと、名前が二重になる
        CheckConstraint(
            "source IN ('manual', 'auto')",
            name="source",
        ),
    )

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

    # 人が付けたのか、会話の要約から自動で付けたのか（ATG-10）。
    #
    # server_default を付ける理由:
    #   既存の行（#28 までに付いたタグ）をすべて manual として埋めるため（ATG-13）。
    #   アプリ側の default だけだと、SQL で直接 INSERT したときに NULL になる
    source: Mapped[str] = mapped_column(
        String(10),
        server_default=TAG_SOURCE_MANUAL,
        default=TAG_SOURCE_MANUAL,
    )

    # この付与が指しているタグ。
    #
    # 必要な理由（ATG-21）:
    #   API は「名前と source」を一緒に返す。Card.tags（secondary 経由）は
    #   中間テーブルを飛ばして Tag を読むので、source が付いてこない。
    #   付与の側からタグを読めるようにして、両方を 1 つの形で返せるようにする。
    #
    # lazy="joined": この行を読むときに Tag も一緒に読む（1 行につき 1 回の問い合わせを増やさない）
    #
    # viewonly=True: 読むだけにする。
    #   これが無いと「Card.tags と同じ列（card_tags.tag_id）に書く関係が 2 つある」
    #   という警告が出る。付け外しは app/crud/tag.py の SQL が行うので、
    #   この関係からは書かない
    tag: Mapped[Tag] = relationship(lazy="joined", viewonly=True)

    @property
    def id(self) -> int:
        """タグの ID。API の出力（CardTagRead）が読む。

        tag_id をそのまま返す理由:
            利用者から見た「タグの ID」はタグの ID であって、付与の ID ではない。
            外すとき（DELETE /cards/{card_id}/tags/{tag_id}）に使うのもこちら。
        """
        return self.tag_id

    @property
    def name(self) -> str:
        """タグの名前。API の出力（CardTagRead）が読む。"""
        return self.tag.name

    def __repr__(self) -> str:
        """デバッグ時に中身が分かる表示にする。"""
        return f"<CardTag card_id={self.card_id} tag_id={self.tag_id} source={self.source}>"


class ConversationTag(Base):
    """「この会話にこのタグが付いている」という 1 つのつながり（#71）。

    仕様は docs/specs/conversation-tags.md §3、理由は docs/25-conversation-tags.md。

    card_tags と分けている理由（CTAG-03）:
        名刺に付くタグは「その人をどう分類するか」、会話に付くタグは
        「その日に何を話したか」で、意味が違う。同じ表に混ぜると、
        名刺の一覧に会話のタグが出たり、その逆が起きたりする。

    タグの語彙（tags）は共通にしている理由（CTAG-01）:
        同じ「在庫管理」という言葉を、名刺にも会話にも使う。
        別の表にすると、名前の変更（PATCH /tags/{tag_id}）を 2 か所に行う必要が出る。

    source の列が無い理由（CTAG-07）:
        保存するのは利用者が確定したタグだけで、自動で付くものが無い。
        区別する相手がいないので列を作らない（card_tags は #29 の自動タグがあるため持つ）。
    """

    __tablename__ = "conversation_tags"

    # ondelete="CASCADE": 会話記録を消すと、その会話へのタグの付与も DB が消す（CTAG-05）
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        primary_key=True,
    )

    # index=True の理由は CardTag.tag_id と同じ
    # （主キーの先頭が conversation_id なので、タグ側からは探せない）
    tag_id: Mapped[int] = mapped_column(
        ForeignKey("tags.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        """デバッグ時に中身が分かる表示にする。"""
        return f"<ConversationTag conversation_id={self.conversation_id} tag_id={self.tag_id}>"
