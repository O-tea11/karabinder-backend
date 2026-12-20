"""名刺（cards）の API 入出力スキーマ。

このファイルがやっていること:
    API でやり取りする JSON の形を Pydantic のクラスとして定義する。
    FastAPI はこのクラスを読んで、リクエストの検証・レスポンスの整形・
    OpenAPI 仕様の生成を自動で行う。

app/models/card.py（SQLAlchemy）との違い:
    models  = DB のテーブル構造。外部キーやインデックスを持つ
    schemas = API でやり取りする形。クライアントに見せたい項目だけを持つ

    同じ Card を 2 回書いているように見えるが、変わる理由が違う。
    「DB に列を足す」と「API で返す項目を増やす」は別の判断なので分けておく。

用途ごとにクラスを分ける理由:
    CardCreate  作成時の入力。id や created_at は受け取らない（採番は DB の責務）
    CardRead    出力。DB が生成した id・created_at・updated_at を含む
    CardUpdate  編集時の入力。全項目を省略可にして、送られた項目だけを更新する
"""

from datetime import datetime

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, computed_field, field_validator

from app.schemas.conversation import ConversationSummaryRead
from app.schemas.note import NoteRead
from app.schemas.tag import CardTagRead


class CardBase(BaseModel):
    """作成と出力で共通する項目。

    文字数の上限は app/models/card.py の列定義（String(255) など）と揃えている。
    揃えていないと、API の検証は通るのに DB への INSERT で失敗し、
    クライアントには 500（サーバー内部のバグ）が返ってしまう。
    ここで弾けば、原因が分かる 422 を返せる。
    """

    model_config = ConfigDict(
        # 文字列の前後の空白を自動で取り除く。
        # 「氏名に半角スペースだけを送る」ケースを name の min_length=1 で
        # 弾けるようになる（空白を除いた結果が空文字になるため）。
        # OCR の結果には余分な空白が混ざりやすいので、入口で整えておく
        str_strip_whitespace=True,
    )

    # 氏名だけが必須。
    # min_length=1 は「空文字を許さない」指定。これがないと "" が登録でき、
    # 一覧に名前のない行が並ぶことになる
    name: str = Field(
        min_length=1,
        max_length=255,
        description="氏名",
        examples=["山田太郎"],
    )

    # 以下はすべて任意。OCR の結果が不完全でも登録できるようにするため
    # （詳細は app/models/card.py の docstring を参照）
    name_kana: str | None = Field(
        default=None,
        max_length=255,
        description="よみ（五十音順の並べ替えや読みでの検索に使う）",
        examples=["やまだたろう"],
    )
    company: str | None = Field(default=None, max_length=255, examples=["株式会社サンプル"])
    department: str | None = Field(default=None, max_length=255, examples=["開発部"])
    job_title: str | None = Field(
        default=None, max_length=255, description="役職", examples=["部長"]
    )
    phone: str | None = Field(
        default=None,
        max_length=50,
        description="電話番号（将来 phonenumbers で正規化する予定）",
        examples=["03-1234-5678"],
    )
    # EmailStr（メールアドレスの形式を検証する型）を使っていない理由:
    # OCR が「@」を「a」と読み違えた場合に登録自体ができなくなる。
    # 名刺の記録を残すことが目的なので、入力を拒否するより、
    # 誤りを後から直せる方が利用者の負担が小さい
    email: str | None = Field(default=None, max_length=255, examples=["yamada@example.com"])
    industry: str | None = Field(
        default=None,
        max_length=100,
        description="業界（Phase 6 で LLM が推定して入れる）",
        examples=["製造"],
    )
    # 名刺画像は入力では受け取らない。アップロードの API（POST /cards/{id}/image）だけが
    # 書き込む（docs/specs/card-image.md IMG-04、docs/11-card-image.md §5）。
    # 出力の image_url は CardRead が組み立てる
    # 型を AwareDatetime にしている理由:
    #   datetime だと "2026-12-08T10:30:00"（オフセットなし）も通ってしまう。
    #   この値は DB セッションのタイムゾーン設定で解釈されるため、
    #   「10:30 JST のつもり」が 10:30 UTC（= 19:30 JST）として
    #   保存されることがある。9 時間ずれる。
    #   AwareDatetime は「タイムゾーン情報を持つ日時」だけを受け付けるので、
    #   曖昧な値は 422 で弾かれ、サーバーが勝手に解釈することがなくなる。
    captured_at: AwareDatetime | None = Field(
        default=None,
        description=(
            "名刺を撮影した日時。会話記録と紐づける基準になる。"
            "タイムゾーン（+09:00 や Z）を必ず付けて送ること"
        ),
        examples=["2026-12-08T10:30:00+09:00"],
    )


class CardCreate(CardBase):
    """POST /cards で受け取る入力。

    CardBase と同じ項目をそのまま使う。
    クラスを分けているのは、作成時だけの項目が将来増えたときに
    出力側（CardRead）に影響させないため。
    """


class CardRead(CardBase):
    """API が返す名刺の形。

    from_attributes=True を付ける理由:
        Pydantic は既定で dict からしか変換できない。これを付けると
        「属性でアクセスできるオブジェクト」からも変換できるようになり、
        SQLAlchemy のモデル（Card）をそのまま渡せる。

            CardRead.model_validate(card_orm)

        Pydantic v1 では orm_mode = True という名前だった設定。
    """

    model_config = ConfigDict(from_attributes=True)

    id: int = Field(description="名刺の ID（DB が自動で採番する）", examples=[1])

    # この名刺が属する人物（docs/specs/people.md PSN-17）。
    #
    # 名刺の ID とは別の識別子。同じ人物の名刺をまとめると、
    # この値が同じになる（まとめ方は PATCH /cards/{card_id}/person）。
    # 既定値を付けない理由は last_met_at・tags と同じ（required のままにする）
    person_id: int = Field(
        description="この名刺が属する人物の ID（名刺の ID とは別の識別子）",
        examples=[101],
    )
    created_at: datetime = Field(description="登録日時（DB の時計で記録される）")
    updated_at: datetime = Field(description="最終更新日時")

    # 最後に会った日（会話記録の met_at の最大値）。
    #
    # cards の列ではなく、conversations から計算する値。
    # そのためモデル（Card）からは変換できず、route が組み立てて入れる。
    #
    # 既定値を付けていない理由:
    #   null になりうる（会話記録が 1 件も無い名刺）が、項目そのものは
    #   必ず返す。既定値を付けると OpenAPI の required から外れ、
    #   生成される型が last_met_at?: string | null になってしまう
    #   （CARD-57 と同じ理由。docs/10-phase4-conversations.md 3.2）。
    last_met_at: datetime | None = Field(
        description="最後に会った日時（会話記録の最大の met_at）。会話記録が無ければ null",
        examples=["2026-12-08T01:30:00Z"],
    )

    # 名刺に付いたタグ（#28。docs/specs/tags.md TAG-22）。名前の順。
    #
    # 会話記録と違って一覧にも含める理由:
    #   タグは短い文字列で、名刺 1 枚に数個しか付かない。一覧の画面で
    #   タグを見せたいので、応答が大きくなる心配より使い勝手を取る。
    # 既定値を付けない理由は last_met_at・conversations と同じ（required のままにする）
    # 読み取り元を tag_links にしている理由（ATG-21）:
    #   source（手動か自動か）は card_tags の行が持っている。
    #   Card.tags は中間テーブルを飛ばして Tag を読むので source が付いてこない。
    #   validation_alias で読み取り元だけを変える（出力の項目名は tags のまま）。
    tags: list[CardTagRead] = Field(
        validation_alias="tag_links",
        description="この名刺に付いたタグ（名前の順）。無ければ空の配列",
    )

    @field_validator("tags")
    @classmethod
    def _sort_tags_by_name(cls, value: list[CardTagRead]) -> list[CardTagRead]:
        """タグを名前の順に並べる（TAG-10）。

        ここで並べ替える理由:
            Card.tags は relationship の order_by で並ぶが、tag_links は
            card_tags の行の並び（付けた順）で返る。
            どの環境でも同じ順にするため、文字コード順に揃える。
        """
        return sorted(value, key=lambda tag: tag.name)

    # DB の image_key（ストレージ上のキー）を読み込むためだけの項目。
    # exclude=True にすると、レスポンスにも OpenAPI にも出ない。
    # キーを外に出さない理由: 利用者が知る必要がなく、ストレージの中の配置を見せないため
    image_key: str | None = Field(default=None, exclude=True)

    @computed_field(  # type: ignore[prop-decorator]
        description=(
            "名刺画像を取得する API の相対パス（GET /cards/{id}/image）。画像が無ければ null。"
            "取得にはログインが必要（Authorization ヘッダーを付ける）"
        ),
        examples=["/cards/1/image"],
    )
    @property
    def image_url(self) -> str | None:
        """画像を取得する URL を組み立てる（docs/specs/card-image.md IMG-05）。

        computed_field について:
            「他の項目から計算して求める項目」を出力に加える Pydantic の仕組み。
            入力としては受け取らず、出力と OpenAPI にだけ現れる。

        相対パスにしている理由:
            API のホスト名（ローカル・本番）はフロントが知っているので、
            フロントが API のベース URL とつなげて使う。サーバーが自分のホスト名を
            知らなくて済む。
        """
        if self.image_key is None:
            return None
        return f"/cards/{self.id}/image"


class CardDetailRead(CardRead):
    """GET /cards/{id} が返す形。名刺に会話記録を加えたもの。

    一覧（GET /cards）と分けている理由:
        一覧に会話記録を含めると、名刺 1 件につき会話記録の配列が付き、
        人数が増えるほど応答が重くなる（仕様書 cards.md CARD-53）。
        一覧で要るのは「誰がいるか」で、会話の中身は詳細を開いてから。

    ConversationSummaryRead を使う理由:
        文字起こし（transcript）を含まない形。詳細はいちばんよく開く画面なので、
        ここに全文を載せると開くたびに数 MB を転送することになる。
        全文は GET /conversations/{id} で取得する
        （docs/10-phase4-conversations.md 3.1）。

    並び順:
        met_at の降順（同じ値のときは id の降順）。
        モデルの Card.conversations に order_by を書いてあるので、
        ここでは並べ替えを指定していない。
    """

    # 既定値を付けていない理由:
    #   default_factory=list を付けると、Pydantic はこの項目を
    #   「省略できる」と判断し、OpenAPI の required から外れる。
    #   すると生成される型が conversations?: ... になり、
    #   フロントは card.conversations?.map(...) と書く必要が出てくる。
    #   「0 件でも空の配列を返す」(CARD-57)は、その分岐を書かせないための
    #   決まりなので、required のままにする。
    #   この形を組み立てるのは route だけで、selectinload で読み込み済みの
    #   Card から変換するため、値が欠けることはない。
    conversations: list[ConversationSummaryRead] = Field(
        description="この名刺の会話記録（会った日時の降順）。文字起こしは含まない",
    )

    # メモ（#15）。会話記録と同じ理由で既定値を付けない（0 件でも空の配列を返す）。
    # メモは人が手で書くもので 1 件が短いため、本文をそのまま含めている
    # （機械が生成する transcript とは性質が違う。NOTE-18）
    notes: list[NoteRead] = Field(
        description="この名刺のメモ（登録の新しい順）",
    )


class CardUpdate(BaseModel):
    """PATCH /cards/{id} で受け取る入力。全項目が任意。

    CardBase を継承していない理由:
        CardBase の name は必須（`name: str`）なので、継承すると
        「氏名を送らない編集」ができなくなる。
        編集では「送られた項目だけを更新する」ので、全項目を任意として
        別に定義する必要がある。

        項目の定義が二重になるが、PATCH は「省略できる」という点で
        作成とは性質が違うため、分けた方が読み手に意図が伝わる。

    「省略」と「null を送る」の違い:
        PATCH では、この 2 つを区別しなければならない。

            {"company": "新しい会社"}  会社名を更新する
            {}                         何も更新しない（company は変えない）
            {"company": null}          会社名を空にする（消す）

        Pydantic は「値が渡されたかどうか」を覚えているので、
        model_dump(exclude_unset=True) で「送られた項目だけ」を取り出せる。
        既定値（None）と区別できるのがこの仕組みの要点。

    氏名だけ null を拒否する理由:
        cards テーブルの name は NOT NULL。
        他の項目は NULL 許可なので「null を送って消す」が成り立つが、
        氏名を null にすると DB への UPDATE が失敗し、
        原因の分からない 500 が返ってしまう。
        入口で弾いて 422 を返す（Issue #6 と同じ考え方）。
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="氏名。省略は可。null は不可（必須の項目なので消せない）",
        examples=["山田太郎"],
    )
    name_kana: str | None = Field(default=None, max_length=255, examples=["やまだたろう"])
    company: str | None = Field(default=None, max_length=255, examples=["株式会社サンプル"])
    department: str | None = Field(default=None, max_length=255, examples=["開発部"])
    job_title: str | None = Field(default=None, max_length=255, examples=["部長"])
    phone: str | None = Field(default=None, max_length=50, examples=["03-1234-5678"])
    email: str | None = Field(default=None, max_length=255, examples=["yamada@example.com"])
    industry: str | None = Field(default=None, max_length=100, examples=["製造"])
    captured_at: AwareDatetime | None = Field(
        default=None,
        description="撮影日時。タイムゾーンを必ず付けて送ること",
        examples=["2026-12-08T10:30:00+09:00"],
    )

    @field_validator("name")
    @classmethod
    def name_must_not_be_null(cls, value: str | None) -> str | None:
        """氏名に null が送られた場合を 422 にする。

        field_validator について:
            Field() の条件（min_length など）では表せない検証を書く仕組み。
            この関数は「name という項目に値が渡されたとき」に呼ばれる。

        なぜ型注釈だけでは防げないのか:
            name: str | None と書くと、Pydantic は null を正しい値として扱う。
            「省略はできるが、null は駄目」は型では表せないため、
            ここで明示的に弾いている。

        ValueError を raise する理由:
            Pydantic は検証中の ValueError を集約し、FastAPI が
            422 とエラー内容の JSON に変換する。
            HTTPException を直接投げるより、他の検証エラーと同じ形で返る。
        """
        if value is None:
            raise ValueError("氏名は空にできません（項目ごと省略してください）")
        return value
