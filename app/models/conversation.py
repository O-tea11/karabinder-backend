"""会話記録（conversations テーブル）のモデル定義。

このテーブルが表すもの:
    名刺 1 枚に対して、その相手と話した 1 回ぶんの記録。
    同じ相手に何度も会うので、名刺 1 件に対して会話記録は複数になる（1 対多）。

owner_id を持たない理由:
    会話記録は必ず名刺にひもづく。名刺には持ち主（owner_id）があるので、
    「この会話記録は誰のものか」は名刺をたどれば決まる。
    両方に持ち主を書くと、片方だけ書き換わって食い違う余地ができる
    （仕様書 docs/specs/cards.md §10.1、docs/specs/conversations.md CONV-03）。

文字起こしと要約を String ではなく Text にしている理由:
    1 時間の会話の文字起こしは数万文字になりうる。
    String(n) は上限を決める型なので、どの数字を選んでも
    「超えたら保存できない」問題が残る。
    PostgreSQL では varchar と text の性能差は無いため、
    上限を決める理由が無い列は text にする。
"""

from datetime import datetime
from typing import TYPE_CHECKING

from pgvector.sqlalchemy import Vector
from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.embeddings import EMBEDDING_DIMENSIONS
from app.db.base import Base
from app.models.card import Card

if TYPE_CHECKING:
    # 型の注釈にだけ使う。pain_point.py もこのファイルを参照するので、
    # 実行時に import すると循環 import になる
    from app.models.pain_point import PainPoint
    from app.models.recording import Recording
    from app.models.tag import Tag


class Conversation(Base):
    """ある名刺の相手と話した 1 回ぶんの記録。"""

    __tablename__ = "conversations"
    __table_args__ = (
        # 共有範囲は決まった 2 つの値だけ（#74。docs/specs/team-sharing.md §2.3）
        CheckConstraint("share_scope IN ('private', 'team')", name="share_scope"),
        CheckConstraint(
            "recording_share_scope IN ('private', 'team')", name="recording_share_scope"
        ),
        # 会話を共有せずに録音だけを共有する状態を、DB でも作れないようにする（TEAM-04）。
        # API（TEAM-14）だけで止めると、別の経路（ジョブ・手での修正）で作れてしまう
        CheckConstraint(
            "recording_share_scope = 'private' OR share_scope = 'team'",
            name="recording_needs_conversation",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)

    # 持ち主（#67。docs/specs/conversation-participants.md PART-06）。
    #
    # card_id を置き換えた理由:
    #   会話には複数の名刺が参加でき（PART-01）、参加者が 0 人になることもある
    #   （相手の名刺を消したあと。PART-13）。参加者から持ち主をたどる形だと、
    #   0 人になった時点で「誰のデータか」が分からなくなり、
    #   他のユーザーから見えないことを保証できない。
    #
    # ondelete="CASCADE": ユーザーを消すと、その会話記録も DB が消す。
    # index=True: 未割当の一覧（GET /conversations?unassigned=true）など、
    #   持ち主で絞り込んで読むため
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
    )

    # 会った日時。必須にしている理由:
    #   「いつ会ったか」は会話記録の軸になる値で、一覧の並び順
    #   （Issue #14 の「最後に会った日」）にも使う。
    #   空を許すと、並べ替えのたびに「日時が無い記録をどう扱うか」を
    #   決めなければならなくなる。録音を始めた時刻が必ず分かるので、
    #   埋められない場面は無い。
    #
    # DateTime(timezone=True) で timestamptz になる。
    # 入力にタイムゾーンを必須とする理由は docs/05-phase3-cards-crud.md 5.4
    met_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    # イベント名（「◯◯展示会」など）。任意。
    # 名刺交換の場を思い出す手がかりになり、同じイベントで会った人を
    # まとめて見たくなる（将来の絞り込みの候補）
    event_name: Mapped[str | None] = mapped_column(String(255))

    # 録音の場所（オブジェクトストレージ上のキー）。任意。
    #
    # 音声そのものは DB に入れない（docs/07-storage.md）。
    # 録音をアップロードするまでは埋まらないので任意にしている。
    #
    # 名前が audio_key で、API が返すのが audio_url である理由:
    #   ここに入るのはストレージ上のキー（例: conversations/42/audio）で、
    #   URL ではない。キーをそのまま外に出すと、ストレージの中の配置を
    #   見せることになるうえ、利用者には使えない値になる。
    #   API は GET /conversations/{id}/audio への相対パスを返す
    #   （名刺画像の image_key / image_url と同じ。docs/specs/card-image.md IMG-05）。
    #
    # 書き込めるのはアップロードの API だけで、編集（PATCH）では変えられない
    # （AUD-04）。
    audio_key: Mapped[str | None] = mapped_column(String(1024))

    # これから届く録音の本数（#69。REC-12）。
    #
    # 0 の会話は「旧方式」とみなし、conversations.audio_key を使う（REC-13）。
    # 1 以上なら recordings テーブルの側を使う。
    #
    # 本数を先に受け取る理由:
    #   「全部そろったら文字起こしを始める」（REC-39）を判断するには、
    #   何本来る予定かが分かっている必要がある。
    #   届いた数だけで判断すると、2 本目を待たずに 1 本目で始めてしまう。
    recording_count: Mapped[int] = mapped_column(Integer, server_default="0", default=0)

    # 会話ごとのメモ（#69。docs/specs/conversation-notes-recordings.md REC-01）。
    #
    # 名刺のメモ（notes テーブル）と分けている理由:
    #   名刺のメモは「その人について覚えておくこと」、会話のメモは
    #   「その日に話したこと・次にすること」。混ぜると、名刺を開いたときに
    #   どの日の話か分からないメモが並ぶ。
    #
    # テーブルではなく列にしている理由（REC-02）:
    #   1 つの会話に対して 1 件でよい（名刺のメモのように何枚も書き足さない）。
    #   必要になったらテーブルに分ける。
    #
    # Text にする理由は transcript と同じ（CONV-02）。長さを決められない
    note: Mapped[str | None] = mapped_column(Text, default=None)

    # 会話の共有範囲（#74。docs/specs/team-sharing.md TEAM-03）。
    #   private … 自分のみ（既定。今までの「本人だけが見られる」）
    #   team    … 同じチームのメンバーが、チーム用の API で読める
    # server_default を付ける理由: 既にある会話を、マイグレーションで private にする
    share_scope: Mapped[str] = mapped_column(
        String(16), server_default="private", default="private"
    )

    # 録音（と、録音から作った文字起こし）の共有範囲（TEAM-04・TEAM-21）。
    # 会話と別に持つ理由:
    #   要約やメモは見せてよいが、相手の声そのもの（と、その一字一句）は見せたくない、
    #   という使い分けを Issue #74 が求めている
    recording_share_scope: Mapped[str] = mapped_column(
        String(16), server_default="private", default="private"
    )

    # 文字起こしの全文。任意（Phase 4 の時点では手入力・Phase 5 以降で自動生成）。
    # 要約だけでなく全文も残すのは、要約が取りこぼした細部を
    # 後から確認できるようにするため（要件の「生の文字起こしと要約の両方を保存」）
    transcript: Mapped[str | None] = mapped_column(Text)

    # 要約。任意。一覧や振り返りで読むのはこちら
    summary: Mapped[str | None] = mapped_column(Text)
    # summary のベクトル（docs/specs/embeddings.md EMB-05・EMB-06）。
    # NULL は「まだ作っていない（作る必要がある）」の印。要約が書き換わると NULL に戻す。
    #
    # deferred=True にする理由:
    #   1 件で 1,024 個の数（約 4 KB）になる。一覧・名刺の詳細・CSV は使わないのに、
    #   既定のままだと会話記録を読むたびに毎回運ばれてくる。
    #   使うとき（ベクトルのジョブ、#31 の検索）だけ読む。
    #
    # 型の注釈を list[float] にしている理由:
    #   書き込みも読み出しも list[float]（pgvector の Python パッケージが DB の値を list に直す）。
    #   「まだ作っていない」かどうかは `is None` で見る。`if vector:` だと、
    #   NULL と空のリストの区別がつかない書き方になる
    summary_embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIMENSIONS), deferred=True
    )

    # 要約からタグと業界を推定した日時（#29。ATG-15）。
    #
    # 列を持つ理由:
    #   推定を会話記録ごとに 1 度だけにするため（ATG-16）。
    #   これが無いと、ジョブが積み直されるたびに、利用者が外した自動タグが復活する。
    #   「推定したか」を industry やタグの有無から判断できないのは、
    #   どちらも「推定したが該当なし」という結果がありうるため
    classified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    # この会話に届いている録音（#69。REC-38）。
    #
    # order_by: 位置の昇順。到着の順番は当てにならない（2 本目が先に届くことがある）ので、
    #   録音した順に並べる。指定しないと並びが DB の都合になる。
    #
    # cascade="all, delete-orphan" を付けない理由:
    #   会話を消したときの録音の行の削除は DB の ON DELETE CASCADE に任せる
    #   （passive_deletes=True）。ストレージ上の音声の削除は別の話で、
    #   いまは会話の削除で消していない（録音の削除 API も無い。#70 以降で扱う）
    recordings: Mapped[list["Recording"]] = relationship(
        order_by="Recording.position",
        passive_deletes=True,
    )

    # この会話に参加した名刺（PART-16・PART-17）。
    #
    # secondary="conversation_participants" で中間テーブルを飛ばして読む（多対多）。
    #
    # viewonly=True にする理由:
    #   参加者の付け外しは SQL（INSERT・DELETE）で行う（app/crud/participant.py）。
    #   1 回の PUT で追加と削除をまとめて反映する必要があり（PART-22）、
    #   ORM のリストの差し替えに任せると、発行される SQL の順番が読めない。
    #   読むためだけの関係にしておけば、書き込みの経路が 1 つに決まる。
    #
    # order_by: 名刺 ID の昇順（PART-17）。指定しないと並びが DB の都合になる。
    #
    # passive_deletes を付けない理由:
    #   viewonly=True の関係は書き込みを行わないので、削除の任せ方を
    #   指定しても意味がない（SQLAlchemy が警告を出す）。会話を消したときの
    #   参加関係の削除は、DB の ON DELETE CASCADE が行う
    participants: Mapped[list[Card]] = relationship(
        secondary="conversation_participants",
        order_by="Card.id",
        viewonly=True,
    )

    # この会話から抜き出した課題（#27。docs/specs/pain-points.md）。
    #
    # lazy="selectin" にする理由（PAIN-22）:
    #   課題は、会話記録を返す API のすべて（名刺の詳細・会話記録の一覧・1 件取得）で
    #   返す。selectin にしておくと、会話記録を何件読んでも
    #   「その会話記録の課題をまとめて 1 回で読む」SELECT が 1 回増えるだけで済む。
    #   呼ぶ側ごとに selectinload を書き足す作りだと、書き忘れた API だけが
    #   会話記録の件数ぶん問い合わせる（N+1）ことになる。
    #
    # order_by: 指定しないと並び順が DB の都合になる。モデルが出した順（position）で返す。
    # cascade="all, delete-orphan": 抽出のジョブが課題を入れ替えるとき、
    #   リストから外した課題を SQLAlchemy が DELETE する。
    # passive_deletes=True: 会話記録を消したときの課題は、DB の ON DELETE CASCADE が消す
    #   （SQLAlchemy が先に 1 行ずつ DELETE しない）
    # この会話に付いたタグ（#71。docs/specs/conversation-tags.md）。
    #
    # secondary="conversation_tags" で中間テーブルを飛ばして読む。
    # 名刺のタグ（Card.tags）と同じ作りだが、source を返す必要が無いので
    # 中間テーブル側の関係（tag_links）は持たない。
    #
    # order_by に collate("C") を付ける理由は Card.tags と同じ（CTAG-16）。
    # 文字の並べ方は DB の設定で決まるため、環境によって順番が変わらないようにする
    tags: Mapped[list["Tag"]] = relationship(
        secondary="conversation_tags",
        order_by='Tag.name.collate("C")',
        passive_deletes=True,
    )

    pain_points: Mapped[list["PainPoint"]] = relationship(
        back_populates="conversation",
        order_by="PainPoint.position",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="selectin",
    )

    @property
    def participant_card_ids(self) -> list[int]:
        """参加している名刺の ID（昇順。PART-34）。

        スキーマ（ConversationSummaryRead）が from_attributes で読む。
        participants は Card のリストなので、API に返す形（ID の配列）に
        変えるところをモデル側に置き、出力の形を組み立てる場所を 1 つにする。

        互換の card_id をここに置かない理由:
            #67 より前は card_id が列だった。同じ名前の Python の property を
            置くと、Conversation.card_id == 1 のような問い合わせが
            「property と数値の比較」になって WHERE false になり、
            0 件が返るのに誰も気づかない。
            列を消したままにしておけば、古い書き方は実行時に落ちる。
            互換の値は出力スキーマ側で組み立てる（PART-35）。
        """
        return [card.id for card in self.participants]

    def __repr__(self) -> str:
        """デバッグ時に中身が分かる表示にする。"""
        return f"<Conversation id={self.id} owner_id={self.owner_id} met_at={self.met_at}>"
