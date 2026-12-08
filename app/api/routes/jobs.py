"""ジョブ（/jobs）。仕様は docs/specs/jobs.md §7。

ジョブを積む API はここには無い。ジョブは各機能（OCR など）がアプリの内部から積み、
ジョブ ID を利用者に返す。利用者はその ID でここに状態を聞きに来る（ポーリング）。
"""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, status
from redis.exceptions import RedisError

from app.api.deps import CurrentUser, JobQueue
from app.schemas.job import JobRead
from app.workers.queue import fetch_job, job_owner_id, public_status

router = APIRouter(prefix="/jobs", tags=["jobs"])

_NOT_FOUND = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="ジョブが見つかりません")


@router.get(
    "/{job_id}",
    responses={
        404: {"description": "ジョブが無い、期限切れで消えた、または他のユーザーのジョブ"},
        503: {"description": "ジョブキュー（Redis）に接続できない"},
    },
)
def read_job(
    job_id: Annotated[str, Path(min_length=1, max_length=64)],
    user: CurrentUser,
    queue: JobQueue,
) -> JobRead:
    """自分が積んだジョブの状態を返す。

    他のユーザーのジョブは、存在しない場合と同じ 404 にする（JOB-10）。
    403 にすると「その ID のジョブは存在する」ことが分かってしまうため。
    """
    try:
        job = fetch_job(job_id, connection=queue.connection)
        if job is None or job_owner_id(job) != user.id:
            raise _NOT_FOUND
        rq_status = job.get_status()
    except RedisError:
        # つながらない・時間切れなど。「ジョブが無い（404）」とは区別する
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ジョブキューに接続できません",
        ) from None

    return JobRead(
        id=job.id,
        status=public_status(rq_status),
        enqueued_at=job.enqueued_at,
        started_at=job.started_at,
        ended_at=job.ended_at,
    )
