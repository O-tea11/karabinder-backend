"""会話記録（conversations）の API 入出力スキーマ。

名刺（app/schemas/card.py）と同じ考え方で、用途ごとにクラスを分ける。

    ConversationCreate       追加時の入力。card_id は URL から決まるので受け取らない
    ConversationUpdate       編集時の入力。全項目を省略可にする
    ConversationSummaryRead  一覧・名刺の詳細の出力。文字起こしを含まない
    ConversationRead         1 件取得・追加・編集の出力。文字起こしを含む

録音（audio_key）を入力に含めない理由:
    書き込めるのはアップロードの API（POST /conversations/{id}/audio）だけ。
    入力で指定できると、保存していない音声のキーを書けてしまい、
    「録音があることになっているのに取れない」状態を作れる（AUD-04）。

card_id を入力に含めない理由:
    追加は POST /cards/{card_id}/conversations で、どの名刺に付けるかは
    URL が決めている。本文にも書けるようにすると、URL と本文で違う名刺を
    指せてしまい、「どちらを信じるか」という判断が必要になる
    （名刺の owner_id を入力に含めないのと同じ理由。docs/09-authorization.md §5）。
"""

from datetime import datetime

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
)

from app.schemas.tag import TagRead


class ConversationBase(BaseModel):
    """追加と出力で共通する項目。

    文字数の上限は app/models/conversation.py の列定義と揃えている
    （揃えていないと、API の検証は通るのに INSERT で失敗して 500 になる）。
    transcript と summary は列が text（上限なし）なので、ここでも上限を付けない。
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    # 会った日時。必須。
    # AwareDatetime にしてタイムゾーンを必須にする理由は
    # docs/05-phase3-cards-crud.md 5.4（オフセットの無い値は、DB の
    # タイムゾーン設定で解釈されて意図とずれる）
    met_at: AwareDatetime = Field(
        description="会った日時。タイムゾーン（+09:00 や Z）を必ず付けて送ること",
        examples=["2026-12-08T10:30:00+09:00"],
    )

    event_name: str | None = Field(
        default=None,
        max_length=255,
        description="イベント名（名刺交換の場を思い出す手がかり）",
        examples=["◯◯展示会"],
    )
    transcript: str | None = Field(
        default=None,
        description="文字起こしの全文（Phase 5 以降は自動で入る）",
    )
    summary: str | None = Field(
        default=None,
        description="要約（Phase 5 以降は自動で入る）",
    )


class ConversationCreate(ConversationBase):
    """POST /cards/{card_id}/conversations で受け取る入力。

    met_at だけが必須。録音を始めた時点では文字起こしも要約も無いため、
    「会った日時だけ記録しておき、後から埋める」使い方ができる（CONV-01）。
    """


class ConversationUpdate(BaseModel):
    """PATCH /conversations/{id} で受け取る入力。全項目が任意。

    ConversationBase を継承していない理由:
        ConversationBase の met_at は必須なので、継承すると
        「met_at を送らない編集」ができなくなる（CardUpdate と同じ事情）。

    met_at だけ null を拒否する理由:
        列が NOT NULL なので、null を通すと UPDATE が失敗して 500 になる。
        「省略はできるが null は駄目」は型注釈では表せないため、
        field_validator で明示的に弾く（CardUpdate.name と同じ）。
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    met_at: AwareDatetime | None = Field(
        default=None,
        description="会った日時。省略は可。null は不可（必須の項目なので消せない）",
        examples=["2026-12-08T10:30:00+09:00"],
    )
    event_name: str | None = Field(default=None, max_length=255, examples=["◯◯展示会"])
    transcript: str | None = Field(default=None)
    summary: str | None = Field(default=None)

    @field_validator("met_at")
    @classmethod
    def met_at_must_not_be_null(cls, value: datetime | None) -> datetime | None:
        """met_at に null が送られた場合を 422 にする。"""
        if value is None:
            raise ValueError("会った日時は空にできません（項目ごと省略してください）")
        return value


class ConversationSummaryRead(BaseModel):
    """一覧や名刺の詳細で返す、文字起こしを含まない形。

    transcript を含めない理由:
        transcript は上限のない text 列で、1 時間の会話なら数万文字になる。
        一覧に含めると、応答の大きさに上限が無くなる。

        実測では、5 万文字の文字起こしを持つ会話記録 20 件の一覧が
        約 3.0 MB になった。一覧で読むのは要約（summary）なので、
        全文はここに載せず、1 件取得（GET /conversations/{id}）で返す。
        詳細は docs/10-phase4-conversations.md 3.1。

    card_id を含める理由:
        編集・削除は /conversations/{id} で呼ぶため、クライアントは
        「この記録がどの名刺のものか」を知る必要がある。

    ConversationBase を継承していない理由:
        あちらは入力（ConversationCreate）用で transcript を含む。
        「出力から 1 項目だけ減らす」書き方はできないため、
        出力側は軽い形を基本にして、全文つきの形がそれを継承する
        （下の ConversationRead）。
    """

    model_config = ConfigDict(from_attributes=True)

    id: int = Field(description="会話記録の ID（DB が自動で採番する）", examples=[1])
    card_id: int = Field(description="ひもづく名刺の ID", examples=[1])
    met_at: datetime = Field(description="会った日時")
    event_name: str | None = Field(default=None, description="イベント名", examples=["◯◯展示会"])
    summary: str | None = Field(default=None, description="要約")
    # 要約から抜き出した、相手の課題（#27。docs/specs/pain-points.md PAIN-21）。
    #
    # 既定値を付けない理由:
    #   既定値があると、生成される型が pain_points?: string[] になり、
    #   フロントが「無いかもしれない」前提で書く必要が出る。
    #   課題が無い会話でも空の配列を必ず返す（CardDetailRead.conversations と同じ考え方）。
    #
    # 文字列の配列にしている理由:
    #   課題は抽出のジョブが書くだけで、API からは 1 件ずつ編集しない（仕様 §1.2）。
    #   id を返しても使い道が無いので、表示に要る文だけを返す
    pain_points: list[str] = Field(
        description=(
            "要約から抜き出した、相手が抱えている課題（会話の中での並び順）。"
            "課題が話されていない・まだ抜き出していない場合は空の配列"
        ),
        examples=[["在庫管理が手作業", "採用が進まない"]],
    )
    # この会話に付いたタグ（#71。docs/specs/conversation-tags.md CTAG-15）。名前の順。
    #
    # 名刺のタグと別に持つ理由:
    #   名刺のタグは「その人をどう分類するか」、会話のタグは「その日に何を話したか」。
    #   混ぜると、一覧でどちらのタグか分からなくなる（CTAG-03）。
    #
    # source を含めない理由:
    #   会話に付くのは利用者が確定したタグだけで、自動で付くものが無い（CTAG-07）。
    #   名刺のタグ（CardTagRead）は #29 の自動タグがあるので source を返す。
    #
    # 既定値を付けない理由は pain_points と同じ（required のままにする）
    tags: list[TagRead] = Field(
        description="この会話に付いたタグ（名前の順）。無ければ空の配列",
        examples=[["二重入力", "在庫管理"]],
    )
    created_at: datetime = Field(description="登録日時（DB の時計で記録される）")
    updated_at: datetime = Field(description="最終更新日時")

    # DB の audio_key（ストレージ上のキー）を読み込むためだけの項目。
    # exclude=True にすると、レスポンスにも OpenAPI にも出ない。
    # キーを外に出さない理由: 利用者が知る必要がなく、
    # ストレージの中の配置を見せないため（名刺画像と同じ。IMG-05）
    audio_key: str | None = Field(default=None, exclude=True)

    @field_validator("pain_points", mode="before")
    @classmethod
    def _pain_point_texts(cls, value: object) -> object:
        """モデルの PainPoint の並びを、文の並びに変える。

        なぜ要るか:
            from_attributes で読むと、conversation.pain_points は
            PainPoint オブジェクトのリストとして渡ってくる。
            API で返したいのは文だけなので、ここで text を取り出す。
            すでに文字列のもの（テストなどで dict から作る場合）はそのまま通す。
        """
        if isinstance(value, list):
            return [getattr(item, "text", item) for item in value]
        return value

    @computed_field(  # type: ignore[prop-decorator]
        description=(
            "録音を取得する API の相対パス（GET /conversations/{id}/audio）。"
            "録音が無ければ null。取得にはログインが必要（Authorization ヘッダーを付ける）"
        ),
        examples=["/conversations/1/audio"],
    )
    @property
    def audio_url(self) -> str | None:
        """録音を取得する URL を組み立てる（AUD-05）。

        computed_field について:
            「他の項目から計算して求める項目」を出力に加える Pydantic の仕組み。
            入力としては受け取らず、出力と OpenAPI にだけ現れる。

        相対パスにしている理由:
            API のホスト名（ローカル・本番）はフロントが知っているので、
            フロントが API のベース URL とつなげて使う。
            サーバーが自分のホスト名を知らなくて済む（名刺画像と同じ）。
        """
        if self.audio_key is None:
            return None
        return f"/conversations/{self.id}/audio"


class ConversationRead(ConversationSummaryRead):
    """1 件取得・追加・編集で返す、文字起こしつきの形。

    transcript を含むのはこの形だけ。全文が必要な画面
    （「全文を見る」）でだけ取得されるようにする。
    """

    transcript: str | None = Field(default=None, description="文字起こしの全文")
