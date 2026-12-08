"""名刺の OCR の下書きと状態のスキーマ。仕様は docs/specs/card-ocr.md §5.3・§6。"""

from typing import Literal

from pydantic import BaseModel, Field

# OCR の状態（docs/specs/card-ocr.md §3）。DB の cards.ocr_status にこの文字列を入れる
OcrStatus = Literal["queued", "running", "done", "failed"]


class CardOcrDraft(BaseModel):
    """OCR で読み取った名刺の項目（下書き）。

    名刺（cards）の項目には書き込まない（OCR-19）。スマホはこの値を入力欄に入れて見せ、
    ユーザーが確認・修正した値を PATCH /cards/{id} で送って確定する。
    項目の名前を CardUpdate とそろえているので、フロントはそのまま入力欄に入れられる。
    """

    name: str | None = Field(default=None, description="氏名")
    company: str | None = Field(default=None, description="会社名")
    department: str | None = Field(default=None, description="部署")
    job_title: str | None = Field(default=None, description="役職")
    phone: str | None = Field(default=None, description="電話番号（E.164。例: +81312345678）")
    email: str | None = Field(default=None, description="メールアドレス")
    lines: list[str] = Field(
        default_factory=list,
        description="読み取った行（上から順）。抽出できなかった項目をユーザーが探すため",
    )


class CardOcrRead(BaseModel):
    """GET /cards/{card_id}/ocr の出力。

    失敗の理由（例外の内容）は含めない（OCR-20）。内部の情報や名刺の文字が含まれうるため。
    """

    status: OcrStatus = Field(
        description="queued（待機中）/ running（読み取り中）/ done（完了）/ failed（失敗）"
    )
    draft: CardOcrDraft | None = Field(description="下書き。status が done のときだけ値がある")
