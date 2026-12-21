"""名刺（cards テーブル）のモデル定義。"""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, query_expression, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.conversation import Conversation
    from app.models.note import Note
    from app.models.person import Person
    from app.models.tag import CardTag, Tag


# OCR の状態（docs/specs/card-ocr.md §6）。
#
# 定数にする理由（#70 で追加）:
#     再試行（POST /cards/{card_id}/ocr/retry）が "failed" かどうかを見る。
#     文字列をそのまま書くと、綴りを間違えても気づけない。
OCR_STATUS_QUEUED = "queued"
OCR_STATUS_RUNNING = "running"
OCR_STATUS_DONE = "done"
OCR_STATUS_FAILED = "failed"


class Card(Base):
    """名刺 1 枚を表す。

    SQLAlchemy 2.0 の書き方:
        Mapped[型] と mapped_column() を使う。1.x の Column() と違い、
        型ヒントから「NULL を許すか」を判断できる。

            Mapped[str]         → NOT NULL（必須）
            Mapped[str | None]  → NULL 許可（任意）

        型を書くことがそのままスキーマの定義になるため、
        Pydantic と同じ考え方で書ける（mypy も型を追える）。

    なぜ氏名以外をすべて任意にしているのか:
        OCR の結果は完全ではなく、名刺に部署や役職が書かれていない場合もある。
        必須にすると「読み取れなかったので登録できない」状態になってしまう。
        確実に埋まるのは氏名だけなので、それ以外は後から編集できる前提にする。
    """

    __tablename__ = "cards"

    # 主キー。整数の自動採番（PostgreSQL では identity 列になる）
    id: Mapped[int] = mapped_column(primary_key=True)

    # 持ち主（この名刺を登録したユーザー）。仕様は docs/specs/cards.md 第 10 章、
    # 理由は docs/09-authorization.md。
    #
    # ForeignKey で users.id への外部キーにする。存在しないユーザーの ID は DB が拒否する。
    # ondelete="CASCADE": ユーザーを消すと、その名刺も DB が消す（§6）。
    #   アカウント削除の処理で名刺の削除を書き忘れても、持ち主のいない名刺が残らない。
    # index=True: 一覧は毎回 owner_id で絞り込むため。PostgreSQL は外部キーの列に
    #   自動ではインデックスを作らない（§6.1）
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
    )

    # 所属する人物（docs/specs/people.md PSN-11）。名刺は必ずどれか 1 人に属する。
    #
    # ondelete="CASCADE" にしている理由:
    #   ユーザーを消すと users→people と users→cards の 2 つのカスケードが
    #   同時に発火する。RESTRICT にすると、people が先に消える経路で
    #   「まだ名刺から参照されている」と判断されて削除が失敗しうる。
    #   発火の順番に依存しないよう、人物の削除でも名刺が消える向きにしておく
    #   （詳細は docs/26-people.md）。
    #   この CASCADE は「名刺が属している人物を消す」と名刺まで消す、という
    #   強い向きなので、空になった人物を消す処理は人物の行をロックしてから
    #   残りを数える（app/crud/person.py の _lock_people）。
    #   ロックが無いと、数えている最中に入ってきた名刺が巻き添えで消える。
    #
    # index=True: 人物の履歴（GET /people/{person_id}）は毎回この列で絞り込むため。
    #   PostgreSQL は外部キーの列に自動ではインデックスを作らない
    person_id: Mapped[int] = mapped_column(
        ForeignKey("people.id", ondelete="CASCADE"),
        index=True,
    )

    # 氏名。index=True にすると名前での検索が速くなる。
    # String(255) の長さ指定は PostgreSQL では性能に影響しないが、
    # 「想定外に長い値が入らない」制約として機能する
    name: Mapped[str] = mapped_column(String(255), index=True)

    # よみ。「やまだ たろう」のような読み。五十音順の並べ替えや
    # 読みでの検索に使う（OCR では取得できないため手入力か LLM で補完）
    name_kana: Mapped[str | None] = mapped_column(String(255))

    # 会社名。会社での絞り込みに使うので index を張る
    company: Mapped[str | None] = mapped_column(String(255), index=True)

    department: Mapped[str | None] = mapped_column(String(255))

    # 役職。title という名前は紛らわしい（記事のタイトルなどと混ざる）ので job_title にする
    job_title: Mapped[str | None] = mapped_column(String(255))

    # 電話番号は phonenumbers ライブラリで正規化した形（+81... 形式）で保存する予定。
    # 数値型にしないのは、先頭の 0 が消え、内線番号やハイフンを保持できないため
    phone: Mapped[str | None] = mapped_column(String(50))

    email: Mapped[str | None] = mapped_column(String(255))

    # 業界。Phase 6 で LLM が推定して入れる。
    # 選択肢を固定できないので Enum ではなく文字列にしている
    industry: Mapped[str | None] = mapped_column(String(100), index=True)

    # 名刺画像のストレージ上のキー（例: cards/7/image）。画像が無ければ NULL。
    # 画像そのものを DB に入れない理由: DB の容量とバックアップが膨らみ、
    # 取得のたびに DB の帯域を使う。オブジェクトストレージに置き、場所だけを持つ。
    #
    # 以前は image_url という名前で、利用者が自由な文字列を入れられた。
    # 今はアップロードの API（POST /cards/{id}/image）だけが書き込む。
    # 入力で受け取ると、他人の画像のキーを書き込んで読めてしまうため
    # （docs/specs/card-image.md §2・§3、docs/11-card-image.md §5）
    image_key: Mapped[str | None] = mapped_column(String(1024))

    # ---- 名刺画像の OCR（docs/specs/card-ocr.md §3、docs/15-card-ocr.md §6〜§7）----
    #
    # OCR の状態: queued / running / done / failed。一度も OCR していなければ NULL。
    # Enum 型にしていない理由: 状態を増やすたびに PostgreSQL の型の変更（マイグレーション）が
    # 要るため。値は API の Literal（app/schemas/card_ocr.py の OcrStatus）で縛る
    ocr_status: Mapped[str | None] = mapped_column(String(20))

    # 最新の OCR のジョブ ID。撮り直しで新しいジョブが積まれた後に、古いジョブが
    # 結果を書き込まないようにするために使う（ジョブは書き込む前にこの値と自分の ID を比べる）
    ocr_job_id: Mapped[str | None] = mapped_column(String(64))

    # OCR の下書き（app/schemas/card_ocr.py の CardOcrDraft を JSON にしたもの）。
    # 名刺の項目には書き込まず、ユーザーが確認してから PATCH で確定する（OCR-19）。
    # JSONB にしている理由: 「名刺と一緒に読み書きし、中身で検索しない」まとまりなので、
    # 列を 7 つ足すより 1 つの JSON にまとめる方が単純。JSONB は PostgreSQL の、
    # 解析済みの形で保存する JSON 型（JSON 型より読み出しが速く、中身での検索もできる）
    ocr_draft: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    # 名刺を撮影した日時。会話記録と紐づける基準になる重要な値。
    # timezone=True にすると PostgreSQL の timestamptz 型になり、
    # UTC で保存されてタイムゾーンの情報が失われない
    captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # 作成・更新日時。
    # server_default=func.now() は「既定値を DB 側で入れる」指定。
    # Python 側で datetime.now() を入れると、アプリのサーバーの時計が
    # ずれている場合に不正確になる。DB の時計を正とする
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    # onupdate は UPDATE 文が実行されるときに値を入れ直す指定
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    # 最後に会った日（会話記録の met_at の最大値）。
    #
    # query_expression について:
    #   「列ではなく、問い合わせのときに計算して入れる項目」を宣言する仕組み。
    #   テーブルに列は作られないので、マイグレーションは要らない。
    #
    #   値は crud 側で with_expression(Card.last_met_at, ...) を付けたときに入る。
    #   付けずに取得した場合は None になる。そのため、この項目を API に返す
    #   取得関数（app/crud/card.py の list_cards・get_card・
    #   get_card_detail）には必ず with_expression を付ける。
    #
    # 列にしない理由:
    #   会話記録を足すたびに名刺側を書き換えることになり、
    #   同じ事実が 2 か所に存在して食い違う余地ができる。
    #   集計は読むときに DB に計算させる。
    #
    # Python 側で計算しない理由:
    #   card.conversations を読んで max を取ると、名刺の件数ぶん
    #   問い合わせが増える（N+1）。50 件の一覧で 51 回になる。
    last_met_at: Mapped[datetime | None] = query_expression()

    # この名刺が参加している会話記録（#67。PART-15・PART-16）。
    #
    # Mapped[list["Conversation"]] と secondary で「多対多」になる。
    # 文字列で書いているのは、Conversation がこのファイルを import しているため
    # （実体で書くと循環 import になる。SQLAlchemy は文字列を後から解決する）。
    #
    # #67 より前は conversations.card_id を使った 1 対多で、名刺を消すと
    # 会話も消えた（CONV-05）。複数人の会話を表せるようにしたのに合わせて、
    # 中間テーブル（conversation_participants）を経由する形に変えた。
    #
    # cascade と passive_deletes を付けず viewonly=True にする理由:
    #   名刺を消しても会話は消さない（PART-12）。消えるのは参加関係だけで、
    #   それは DB の ON DELETE CASCADE が行う。delete-orphan を付けると
    #   「card.conversations から外した会話を消す」動きになり、
    #   参加者から外しただけの会話まで消えてしまう。
    #   参加者の付け外しは app/crud/participant.py の SQL に 1 本化する。
    #   viewonly=True の関係は書き込みを行わないので、passive_deletes を
    #   指定しても意味がない（SQLAlchemy が警告を出す）。
    #
    # order_by を指定する理由:
    #   指定しないと並び順が DB の都合になり、実行ごとに変わりうる
    #   （Issue #7 で扱った話と同じ）。新しい順に読むのが自然なので
    #   met_at の降順にし、同じ日時のときは id の降順で確定させる（PART-18）
    conversations: Mapped[list["Conversation"]] = relationship(
        secondary="conversation_participants",
        viewonly=True,
        order_by="desc(Conversation.met_at), desc(Conversation.id)",
    )

    # この名刺に書いたメモ。
    #
    # 会話記録（conversations）と同じ作りにしてある。
    # order_by を指定する理由は同じで、指定しないと並び順が DB の都合になる。
    # メモには「会った日時」が無いので、登録の新しい順（created_at の降順）にする。
    notes: Mapped[list["Note"]] = relationship(
        back_populates="card",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="desc(Note.created_at), desc(Note.id)",
    )

    # この名刺に付いたタグ（#28。docs/specs/tags.md）。
    #
    # secondary="card_tags" で、中間テーブルを飛ばしてタグを読む（多対多）。
    # card.tags に Tag を足し引きすると、SQLAlchemy が card_tags の行を足し引きする。
    #
    # order_by に collate("C") を付ける理由（TAG-10）:
    #   文字の並べ方（照合順序）は DB の設定で決まり、手元（--locale=C）と
    #   CI（既定）で違う。指定しないと、大文字と小文字の順番などが環境で変わる。
    #   C（文字コード順）に固定すると、どの環境でも同じ順に並ぶ。
    #   文字列で書くのは、Tag がこのファイルを import していないため（循環 import を避ける）
    #
    # passive_deletes=True: 名刺を消したときの card_tags の行は、DB の ON DELETE CASCADE が
    #   消す。これが無いと SQLAlchemy が中間テーブルの行を先に 1 行ずつ DELETE する
    tags: Mapped[list["Tag"]] = relationship(
        secondary="card_tags",
        order_by='Tag.name.collate("C")',
        passive_deletes=True,
    )

    # タグの付与（card_tags の行）そのもの。API が source を返すために使う（ATG-21）。
    #
    # tags と両方ある理由:
    #   tags は「付いているタグの一覧」で、絞り込み（?tag=）や並び順の指定に使う。
    #   tag_links は「どう付いたか（手動か自動か）」を読むためのもの。
    #   書き込みはどちらも通さない（app/crud/tag.py が SQL で card_tags を直接書く）。
    #
    # viewonly=True: 読むだけの関係にする。
    #   付け外しは app/crud/tag.py の SQL が行うので、SQLAlchemy に
    #   この関係を通して card_tags を書かせる必要がない。
    #   （passive_deletes は viewonly と併用できない。削除は DB の
    #    ON DELETE CASCADE に任せるので、こちらでは何もしない）
    tag_links: Mapped[list["CardTag"]] = relationship(viewonly=True)

    # 所属する人物（PSN-11）。
    #
    # 1 枚の名刺から人物を辿るための関係。所属を変える処理（PSN-28〜）は
    # person_id の列を書き換え、この関係は読むためだけに使う。
    # 文字列で書いているのは、Person がこのファイルを import しているため
    person: Mapped["Person"] = relationship(back_populates="cards")

    def __repr__(self) -> str:
        """デバッグ時に中身が分かるようにする（print やログで使う）。"""
        return f"Card(id={self.id!r}, name={self.name!r}, company={self.company!r})"
