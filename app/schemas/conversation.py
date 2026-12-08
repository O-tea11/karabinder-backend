"""会話記録（conversations）の API 入出力スキーマ。

名刺（app/schemas/card.py）と同じ考え方で、用途ごとにクラスを分ける。

    ConversationCreate  追加時の入力。card_id は URL から決まるので受け取らない
    ConversationUpdate  編集時の入力。全項目を省略可にする
    ConversationRead    出力。DB が生成した id・card_id・日時を含む

card_id を入力に含めない理由:
    追加は POST /cards/{card_id}/conversations で、どの名刺に付けるかは
    URL が決めている。本文にも書けるようにすると、URL と本文で違う名刺を
    指せてしまい、「どちらを信じるか」という判断が必要になる
    （名刺の owner_id を入力に含めないのと同じ理由。docs/09-authorization.md §5）。
"""

from datetime import datetime

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator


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
    audio_url: str | None = Field(
        default=None,
        max_length=1024,
        description="録音の場所（オブジェクトストレージ上のキー）",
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
    audio_url: str | None = Field(default=None, max_length=1024)
    transcript: str | None = Field(default=None)
    summary: str | None = Field(default=None)

    @field_validator("met_at")
    @classmethod
    def met_at_must_not_be_null(cls, value: datetime | None) -> datetime | None:
        """met_at に null が送られた場合を 422 にする。"""
        if value is None:
            raise ValueError("会った日時は空にできません（項目ごと省略してください）")
        return value


class ConversationRead(ConversationBase):
    """API が返す会話記録の形。

    card_id を含める理由:
        PATCH / DELETE は /conversations/{id} で呼ぶため、
        クライアントは「この記録がどの名刺のものか」を知る必要がある。

    from_attributes=True で SQLAlchemy のモデルからそのまま変換できる。
    """

    model_config = ConfigDict(from_attributes=True)

    id: int = Field(description="会話記録の ID（DB が自動で採番する）", examples=[1])
    card_id: int = Field(description="ひもづく名刺の ID", examples=[1])
    created_at: datetime = Field(description="登録日時（DB の時計で記録される）")
    updated_at: datetime = Field(description="最終更新日時")
