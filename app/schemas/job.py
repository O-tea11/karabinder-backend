"""ジョブの状態の出力スキーマ。仕様は docs/specs/jobs.md §7。"""

from datetime import datetime

from pydantic import BaseModel, Field

from app.workers.queue import PublicJobStatus


class JobRead(BaseModel):
    """GET /jobs/{job_id} の出力。

    ジョブの戻り値と、失敗したときの例外の内容は含めない（JOB-11）。
    例外のメッセージには、内部のファイルのパスや処理していたデータ（名刺の文字など）が
    含まれることがあるため。結果は各機能が DB などに保存して返す。
    """

    id: str = Field(description="ジョブ ID")
    status: PublicJobStatus = Field(
        description="queued（待機中）/ started（実行中）/ finished（完了）/ failed（失敗）"
    )
    enqueued_at: datetime | None = Field(description="キューに積んだ日時（タイムゾーン付き）")
    started_at: datetime | None = Field(description="実行を始めた日時")
    ended_at: datetime | None = Field(description="完了または失敗した日時")
