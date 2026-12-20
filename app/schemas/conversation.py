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

from collections.abc import Iterable
from datetime import datetime
from typing import Annotated

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
    model_validator,
)

from app.schemas.tag import TagRead


class RecordingRead(BaseModel):
    """録音 1 本の出力（#69。REC-30・REC-38）。

    audio_key を返さない理由（AUD-05 と同じ）:
        ストレージ上の場所は内部の都合で、クライアントが知る必要が無い。
        取得は API 経由（GET /conversations/{id}/recordings/{recording_id}）に限る。
    """

    model_config = ConfigDict(from_attributes=True)

    id: int = Field(description="録音の ID", examples=[501])
    position: int = Field(description="何本目か（1 から始まる）", examples=[1])
    conversation_id: int = Field(description="この録音が属する会話の ID", examples=[45])

    @computed_field(  # type: ignore[prop-decorator]
        description="録音を取得する API の相対パス（取得にはログインが必要）",
        examples=["/conversations/45/recordings/501"],
    )
    @property
    def audio_url(self) -> str:
        """録音を取得する URL を組み立てる（AUD-05 と同じ考え方）。"""
        return f"/conversations/{self.conversation_id}/recordings/{self.id}"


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

    # 会話ごとのメモ（#69。docs/specs/conversation-notes-recordings.md REC-05）。
    #
    # 空白だけの入力を null にする理由（REC-07）:
    #   画面の初期値のまま送られた「空のメモ」を内容として保存すると、
    #   「メモを消すと何も無くなる会話」の判定（REC-08）が
    #   「中身がある」側に倒れてしまう。
    note: str | None = Field(
        default=None,
        description="会話ごとのメモ（利用者が手で書く。AI の要約とは別）",
        examples=["次回、資料を持参する。"],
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

    @field_validator("note")
    @classmethod
    def blank_note_is_none(cls, value: str | None) -> str | None:
        """空文字・空白だけのメモを null として扱う（REC-07）。

        str_strip_whitespace=True で前後の空白は落ちているので、
        ここで見るのは「落とした結果が空になったか」だけ。
        """
        if value is not None and not value:
            return None
        return value


class ConversationCreate(ConversationBase):
    """POST /cards/{card_id}/conversations で受け取る入力。

    met_at だけが必須。録音を始めた時点では文字起こしも要約も無いため、
    「会った日時だけ記録しておき、後から埋める」使い方ができる（CONV-01）。
    """


class ConversationStandaloneCreate(ConversationBase):
    """POST /conversations で受け取る入力（#69。REC-20）。

    ConversationCreate と分けている理由:
        あちらは名刺の下（POST /cards/{card_id}/conversations）用で、
        参加する名刺は URL が決める。こちらは名刺が無くても作れる形なので、
        参加名刺を本文で受け取る。

    参加名刺を空にできる理由（REC-22）:
        「名刺をもらえなかった相手との会話」を、仮の名刺を作らずに残せるようにする。
        ただし、参加名刺・メモ・録音の予定がすべて空だと中身が何も無い会話に
        なるので、route が 422 にする（この検証は本文だけでは完結しない）。
    """

    participant_card_ids: list[Annotated[int, Field(ge=1)]] = Field(
        default_factory=list,
        description="参加する名刺の ID（順序は無視する。空でもよい）",
        examples=[[7, 15]],
    )

    recording_count: Annotated[int, Field(ge=0, le=20)] = Field(
        default=0,
        description=(
            "これから送る録音の本数（0〜20）。1 以上にすると、その本数がそろうまで"
            "文字起こしを始めない。作成時に決め、あとから変えられない"
        ),
        examples=[2],
    )

    @field_validator("participant_card_ids")
    @classmethod
    def reject_duplicates(cls, value: list[int]) -> list[int]:
        """同じ名刺 ID を 2 回含む配列を拒む（REC-24、PART-23 と同じ）。"""
        if len(set(value)) != len(value):
            raise ValueError("同じ名刺 ID が 2 回以上含まれています")
        return value

    def has_content(self) -> bool:
        """中身があるかを返す（REC-22）。

        route ではなくここに置く理由:
            「何をもって中身とするか」は入力の意味の話なので、スキーマ側に置く。

        文字起こしと要約も数える理由（セルフレビューで気づいた）:
            メモを消すときの判定（REC-08）は、文字起こしや要約があれば
            「中身がある」と見る。作成のときだけ数えないと、
            「文字起こしだけでは作れないのに、できてしまえば残せる」という
            齟齬になる。入力スキーマは transcript と summary を受け付けるので、
            同じ基準にそろえる。
        """
        return (
            bool(self.participant_card_ids)
            or bool(self.note)
            or bool(self.transcript)
            or bool(self.summary)
            or self.recording_count > 0
        )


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
    # 会話ごとのメモ（#69。docs/specs/conversation-notes-recordings.md REC-05）。
    #
    # 空白だけの入力を null にする理由（REC-07）:
    #   画面の初期値のまま送られた「空のメモ」を内容として保存すると、
    #   「メモを消すと何も無くなる会話」の判定（REC-08）が
    #   「中身がある」側に倒れてしまう。
    note: str | None = Field(
        default=None,
        description="会話ごとのメモ（利用者が手で書く。AI の要約とは別）",
        examples=["次回、資料を持参する。"],
    )
    event_name: str | None = Field(default=None, max_length=255, examples=["◯◯展示会"])
    transcript: str | None = Field(default=None)
    summary: str | None = Field(default=None)

    @field_validator("note")
    @classmethod
    def blank_note_is_none(cls, value: str | None) -> str | None:
        """空文字・空白だけのメモを null として扱う（REC-07）。

        str_strip_whitespace=True で前後の空白は落ちているので、
        ここで見るのは「落とした結果が空になったか」だけ。
        """
        if value is not None and not value:
            return None
        return value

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
        #67 からは会話に複数の名刺が参加できるので、一覧は
        participant_card_ids で返し、card_id は互換のための値にした
        （PART-34・PART-35）。

    ConversationBase を継承していない理由:
        あちらは入力（ConversationCreate）用で transcript を含む。
        「出力から 1 項目だけ減らす」書き方はできないため、
        出力側は軽い形を基本にして、全文つきの形がそれを継承する
        （下の ConversationRead）。
    """

    model_config = ConfigDict(from_attributes=True)

    id: int = Field(description="会話記録の ID（DB が自動で採番する）", examples=[1])
    # 互換のための「代表の名刺 ID」（#67。PART-35）。
    #
    # null になる場合があるので、型を int | None にした:
    #   参加者を全員外した会話（未割当。PART-13）では、代表にできる名刺が無い。
    #   旧いアプリは単一の名刺 ID を前提にしているため、項目自体は残す。
    #
    # 名刺の下の一覧・名刺の詳細・人物の詳細では、その名刺の ID に差し替える
    # （PART-36。app/schemas/conversation.py の with_card_context）
    # 既定を None にして、検証のあとに participant_card_ids から埋める（下の _fill_card_id）。
    # モデル側に property を置かない理由は app/models/conversation.py に書いた
    card_id: int | None = Field(
        default=None,
        description=(
            "互換のための名刺 ID。参加者のうちいちばん小さい ID（名刺の文脈で読むときは"
            "その名刺の ID）。参加者がいなければ null"
        ),
        examples=[1],
    )
    # この会話に参加した名刺の ID（#67。PART-34）。昇順。
    #
    # 既定値を付けない理由は pain_points・tags と同じ（required のままにする）
    participant_card_ids: list[int] = Field(
        description="この会話に参加した名刺の ID（昇順）。参加者がいなければ空の配列",
        examples=[[7, 15]],
    )
    met_at: datetime = Field(description="会った日時")
    event_name: str | None = Field(default=None, description="イベント名", examples=["◯◯展示会"])
    note: str | None = Field(
        default=None,
        description="会話ごとのメモ（#69。利用者が手で書く。無ければ null）",
        examples=["次回、資料を持参する。"],
    )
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
    # これから届く録音の本数（#69。REC-38）。旧方式（単一の録音）では 0
    recording_count: int = Field(
        description="この会話に送られる録音の本数（旧方式の単一録音では 0）",
        examples=[2],
    )
    # 届いている録音（位置の昇順。REC-38）。旧方式では空の配列
    recordings: list[RecordingRead] = Field(
        description="届いている録音（位置の昇順）。旧方式の単一録音では空の配列",
    )
    created_at: datetime = Field(description="登録日時（DB の時計で記録される）")
    updated_at: datetime = Field(description="最終更新日時")

    @model_validator(mode="after")
    def _fill_card_id(self) -> "ConversationSummaryRead":
        """互換のための card_id を、参加名刺の ID から埋める（PART-35）。

        mode="after" にしている理由:
            participant_card_ids の検証が済んだあとに使いたい。
            before だと、ORM のオブジェクトと dict のどちらが来るかで
            書き方を分ける必要がある。

        既に値が入っていれば触らない:
            名刺の文脈で読むときは、その名刺の ID に差し替える（PART-36）。
            差し替えは with_card_context が model_copy で行うので
            ここは通らないが、明示的に組み立てた場合にも上書きしない。
        """
        if self.card_id is None and self.participant_card_ids:
            self.card_id = self.participant_card_ids[0]
        return self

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
        if self.recording_count > 0:
            # 新方式（複数の録音）では、録音ごとの audio_url を recordings が持つ。
            # 会話直下の audio_url を返すと「1 本目だけ取れる」と誤解される（REC-38）
            return None
        if self.audio_key is None:
            return None
        return f"/conversations/{self.id}/audio"


class ConversationRead(ConversationSummaryRead):
    """1 件取得・追加・編集で返す、文字起こしつきの形。

    transcript を含むのはこの形だけ。全文が必要な画面
    （「全文を見る」）でだけ取得されるようにする。
    """

    transcript: str | None = Field(default=None, description="文字起こしの全文")


def with_card_context(
    conversations: Iterable[ConversationSummaryRead], card_id: int
) -> list[ConversationSummaryRead]:
    """名刺の文脈で読む会話の card_id を、その名刺の ID に差し替える（PART-36）。

    なぜ差し替えるか:
        card_id の既定は「参加者のうちいちばん小さい ID」（PART-35）。
        名刺 15 の詳細を開いているのに、card_id が 7（同じ会話に参加している
        別の名刺）になっていると、クライアントは「今見ている名刺の会話か」を
        判断できない。名刺の下の一覧・名刺の詳細・人物の詳細のように、
        どの名刺の文脈かがはっきりしている場所では、その名刺の ID にする。

    model_copy を使う理由:
        Pydantic のモデルは、検証が済んだあとに項目を入れ替えると
        もう一度の検証が走らない。copy で新しい値を入れた写しを作る方が、
        「検証済みの形を保ったまま 1 項目だけ変える」意図に合う。
    """
    return [conversation.model_copy(update={"card_id": card_id}) for conversation in conversations]
