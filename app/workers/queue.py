"""ジョブを積む・取得する（Redis + RQ）。

仕様は docs/specs/jobs.md §5、仕組みと選定理由は docs/08-job-queue.md。

このファイルは FastAPI に依存させない（JOB-05）:
    API からも worker からも、HTTP を通らないコマンドからも使うため。

使い方:
    job = enqueue(ping, "hello", user_id=user.id)   # すぐ戻る。job.id を利用者に返す
    job = fetch_job(job_id)                          # 無ければ None
    public_status(job.get_status())                  # "queued" / "started" / "finished" / "failed"
"""

from collections.abc import Callable
from functools import cache
from typing import Any, Literal

from redis import Redis
from rq import Queue
from rq.exceptions import NoSuchJobError
from rq.job import Job, JobStatus

from app.core.config import Settings, get_settings

# このアプリで使うキューは 1 つだけ。OCR と文字起こしで優先度を分けたくなったら増やす
QUEUE_NAME = "default"

# ジョブの実行時間の上限・残す時間（JOB-04、理由は docs/08-job-queue.md §5.1）
JOB_TIMEOUT_SECONDS = 10 * 60
JOB_RESULT_TTL_SECONDS = 24 * 60 * 60
JOB_FAILURE_TTL_SECONDS = 7 * 24 * 60 * 60

# ジョブの meta に、積んだユーザーの ID を入れるときのキー（JOB-03）
OWNER_META_KEY = "user_id"

PublicJobStatus = Literal["queued", "started", "finished", "failed"]

# RQ の状態 → API で返す状態（§5.2）。ここに無い状態は "failed" にする（JOB-06）
_PUBLIC_STATUS: dict[JobStatus, PublicJobStatus] = {
    JobStatus.CREATED: "queued",
    JobStatus.QUEUED: "queued",
    JobStatus.DEFERRED: "queued",
    JobStatus.SCHEDULED: "queued",
    JobStatus.RATE_LIMITED: "queued",
    JobStatus.READY_TO_ENQUEUE: "queued",
    JobStatus.STARTED: "started",
    JobStatus.FINISHED: "finished",
    JobStatus.FAILED: "failed",
    JobStatus.STOPPED: "failed",
    JobStatus.CANCELED: "failed",
}


def get_redis(settings: Settings | None = None) -> Redis:
    """Redis のクライアントを返す。同じ URL なら同じクライアントを使い回す。

    Redis のクライアントは内部に接続プール（接続の使い回し）を持つので、
    リクエストのたびに作らず 1 つを使い回す（DB の engine と同じ考え方）。
    Settings はハッシュ化できないので、URL の文字列でキャッシュする（docs/07-storage.md §8.1）。
    """
    settings = settings or get_settings()
    return _create_redis(settings.redis_url)


@cache
def _create_redis(url: str) -> Redis:
    # decode_responses は既定の False のままにする。RQ はジョブの中身を
    # バイト列で保存しており、文字列に変換されると読めなくなるため
    return Redis.from_url(url, socket_connect_timeout=5, socket_timeout=10)


def get_queue(settings: Settings | None = None) -> Queue:
    """ジョブを積むキュー（default）を返す。"""
    return Queue(QUEUE_NAME, connection=get_redis(settings))


def enqueue(
    func: Callable[..., Any],
    *args: Any,
    user_id: int,
    settings: Settings | None = None,
    queue: Queue | None = None,
    job_id: str | None = None,
) -> Job:
    """ジョブをキューに積み、すぐに Job を返す（実行は worker が後で行う）。

    user_id を必須にしている理由:
        GET /jobs/{id} で「積んだ本人にだけ状態を見せる」ため、
        誰のジョブかを必ず記録する（JOB-03、docs/08-job-queue.md §6）。

    func は「import できる名前」で Redis に保存され、worker がその名前で import して実行する。
    そのため、関数の中で定義したローカル関数やラムダは積めない。

    queue: 積む先のキュー。API では依存関係（JobQueue）で受け取ったキューを渡す
           （テストでテスト用の Redis に差し替えるため）。省略すると settings から作る。
    job_id: ジョブ ID を自分で決めるときに渡す。OCR では、ジョブを積む前に
            ジョブ ID を名刺に記録しておく必要があるため（docs/specs/card-ocr.md OCR-05）。
            省略すると RQ が UUID を作る。
    """
    return (queue or get_queue(settings)).enqueue_call(
        func,
        args=args,
        timeout=JOB_TIMEOUT_SECONDS,
        result_ttl=JOB_RESULT_TTL_SECONDS,
        failure_ttl=JOB_FAILURE_TTL_SECONDS,
        meta={OWNER_META_KEY: user_id},
        job_id=job_id,
    )


def fetch_job(
    job_id: str, *, settings: Settings | None = None, connection: Redis | None = None
) -> Job | None:
    """ID でジョブを取得する。無い（期限切れで消えた場合を含む）なら None。

    connection を渡すとその Redis から取得する（API では依存関係のキューの接続を使う）。

    Redis に接続できないときは redis の ConnectionError をそのまま送出する。
    「無い」と「つながらない」を区別するため（docs/07-storage.md §6 と同じ考え方）。
    """
    try:
        return Job.fetch(job_id, connection=connection or get_redis(settings))
    except NoSuchJobError:
        return None


def job_owner_id(job: Job) -> int | None:
    """ジョブを積んだユーザーの ID。記録が無ければ None。"""
    owner = job.meta.get(OWNER_META_KEY)
    return owner if isinstance(owner, int) else None


def public_status(status: JobStatus | None) -> PublicJobStatus:
    """RQ の細かい状態を、API で返す 4 種類にまとめる（§5.2）。

    知らない状態（RQ の更新で増えたものなど）は "failed" にする（JOB-06）。
    "queued" にすると、スマホが終わらないジョブをいつまでも待ち続けてしまう。
    """
    if status is None:
        return "failed"
    return _PUBLIC_STATUS.get(status, "failed")
