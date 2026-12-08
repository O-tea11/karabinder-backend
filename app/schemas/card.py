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
    CardUpdate  編集時の入力（Issue #8 で追加予定。全項目を省略可にする）
"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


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
    image_url: str | None = Field(
        default=None,
        max_length=1024,
        description="名刺画像の URL（オブジェクトストレージ上の場所）",
    )
    captured_at: datetime | None = Field(
        default=None,
        description="名刺を撮影した日時。会話記録と紐づける基準になる",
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
    created_at: datetime = Field(description="登録日時（DB の時計で記録される）")
    updated_at: datetime = Field(description="最終更新日時")
