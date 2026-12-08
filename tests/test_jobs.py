"""ジョブキュー（app/workers/）と GET /jobs/{job_id} のテスト。

仕様書 docs/specs/jobs.md §9 の受け入れ条件（T-01〜T-10）に対応する。

本物の Redis に接続する（docker compose up -d が必要）。
テストは Redis の DB 15 を使い、前後で空にする（conftest.py の job_settings）。
worker は別プロセスを立ち上げず、テストの中で SimpleWorker をバーストモード
（キューが空になったら終わる）で動かす。
"""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from rq import SimpleWorker
from rq.job import JobStatus

from app.api.deps import get_job_queue
from app.core.config import Settings
from app.main import create_app
from app.workers.queue import (
    JOB_FAILURE_TTL_SECONDS,
    JOB_RESULT_TTL_SECONDS,
    JOB_TIMEOUT_SECONDS,
    enqueue,
    fetch_job,
    get_queue,
    get_redis,
    public_status,
)
from app.workers.tasks.ping import ping
from tests import job_tasks
from tests.test_auth import bearer, login, register


def run_worker(settings: Settings) -> None:
    """積まれているジョブをすべて実行する（キューが空になったら戻る）。"""
    queue = get_queue(settings)
    SimpleWorker([queue], connection=get_redis(settings)).work(burst=True)


def login_as(client: TestClient, email: str) -> tuple[int, dict[str, str]]:
    """ユーザーを登録してログインし、(ユーザー ID, 認証ヘッダー) を返す。"""
    user_id = register(client, email=email).json()["id"]
    token = login(client, username=email).json()["access_token"]
    return user_id, bearer(token)


# ================================================================ ジョブを積む・実行する


def test_enqueue_records_owner_and_limits(job_settings: Settings) -> None:
    """T-01: 積んだユーザーの ID と、実行時間の上限・残す時間が設定される。"""
    job = enqueue(ping, "hello", user_id=42, settings=job_settings)

    fetched = fetch_job(job.id, settings=job_settings)
    assert fetched is not None
    assert fetched.meta["user_id"] == 42
    assert fetched.timeout == JOB_TIMEOUT_SECONDS == 600
    assert fetched.result_ttl == JOB_RESULT_TTL_SECONDS == 60 * 60 * 24
    assert fetched.failure_ttl == JOB_FAILURE_TTL_SECONDS == 60 * 60 * 24 * 7
    assert fetched.get_status() == JobStatus.QUEUED


def test_ping_job_runs(job_settings: Settings) -> None:
    """T-02: worker が ping を実行し、完了して戻り値が残る。"""
    job = enqueue(ping, "hello", user_id=1, settings=job_settings)

    run_worker(job_settings)

    fetched = fetch_job(job.id, settings=job_settings)
    assert fetched is not None
    assert fetched.get_status() == JobStatus.FINISHED
    assert fetched.return_value() == "pong: hello"


def test_failing_job_is_failed(job_settings: Settings) -> None:
    """T-03: 例外を投げるジョブは failed になる。"""
    job = enqueue(job_tasks.fail, user_id=1, settings=job_settings)

    run_worker(job_settings)

    fetched = fetch_job(job.id, settings=job_settings)
    assert fetched is not None
    assert public_status(fetched.get_status()) == "failed"


def test_fetch_missing_job(job_settings: Settings) -> None:
    assert fetch_job("no-such-job", settings=job_settings) is None


@pytest.mark.parametrize(
    ("rq_status", "expected"),
    [
        (JobStatus.CREATED, "queued"),
        (JobStatus.QUEUED, "queued"),
        (JobStatus.DEFERRED, "queued"),
        (JobStatus.SCHEDULED, "queued"),
        (JobStatus.RATE_LIMITED, "queued"),
        (JobStatus.READY_TO_ENQUEUE, "queued"),
        (JobStatus.STARTED, "started"),
        (JobStatus.FINISHED, "finished"),
        (JobStatus.FAILED, "failed"),
        (JobStatus.STOPPED, "failed"),
        (JobStatus.CANCELED, "failed"),
        # 知らない状態は「待機中」にせず「失敗」にする（JOB-06）
        ("mystery", "failed"),
        (None, "failed"),
    ],
)
def test_public_status(rq_status: JobStatus | str | None, expected: str) -> None:
    """T-04: RQ の状態を、API で返す 4 種類に変換する。"""
    assert public_status(rq_status) == expected  # type: ignore[arg-type]


# ================================================================ GET /jobs/{job_id}


def test_get_own_job(client: TestClient, job_settings: Settings) -> None:
    """T-05: 積んだ直後は queued、worker の後は finished と各日時が返る。"""
    user_id, headers = login_as(client, "taro@example.com")
    job = enqueue(ping, "hello", user_id=user_id, settings=job_settings)

    queued = client.get(f"/jobs/{job.id}", headers=headers)

    assert queued.status_code == 200
    assert queued.json()["status"] == "queued"
    assert queued.json()["started_at"] is None

    run_worker(job_settings)
    finished = client.get(f"/jobs/{job.id}", headers=headers)

    assert finished.status_code == 200
    body = finished.json()
    assert set(body) == {"id", "status", "enqueued_at", "started_at", "ended_at"}
    assert body["id"] == job.id
    assert body["status"] == "finished"
    for field in ("enqueued_at", "started_at", "ended_at"):
        # タイムゾーン付きの ISO 8601
        assert datetime.fromisoformat(body[field]).tzinfo is not None


def test_get_failed_job_hides_error(client: TestClient, job_settings: Settings) -> None:
    """T-06: 失敗したジョブは failed を返し、例外の内容を含まない。"""
    user_id, headers = login_as(client, "taro@example.com")
    job = enqueue(job_tasks.fail, user_id=user_id, settings=job_settings)
    run_worker(job_settings)

    response = client.get(f"/jobs/{job.id}", headers=headers)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert "山田" not in response.text
    assert "RuntimeError" not in response.text


def test_other_users_job_is_not_found(client: TestClient, job_settings: Settings) -> None:
    """T-07: 他のユーザーのジョブと、存在しないジョブは同じ 404。"""
    owner_id, _ = login_as(client, "owner@example.com")
    _, other_headers = login_as(client, "other@example.com")
    job = enqueue(ping, "secret", user_id=owner_id, settings=job_settings)

    others = client.get(f"/jobs/{job.id}", headers=other_headers)
    missing = client.get("/jobs/no-such-job", headers=other_headers)

    assert others.status_code == missing.status_code == 404
    assert others.json() == missing.json() == {"detail": "ジョブが見つかりません"}


def test_get_job_requires_login(client: TestClient, job_settings: Settings) -> None:
    """T-08: 未ログインは 401。"""
    job = enqueue(ping, "hello", user_id=1, settings=job_settings)

    response = client.get(f"/jobs/{job.id}")

    assert response.status_code == 401


def test_get_job_too_long_id(client: TestClient, job_settings: Settings) -> None:
    """job_id は 64 文字まで。"""
    _, headers = login_as(client, "taro@example.com")

    response = client.get(f"/jobs/{'a' * 65}", headers=headers)

    assert response.status_code == 422


def test_redis_unavailable_returns_503(client: TestClient) -> None:
    """T-09: Redis に接続できないときは 503。"""
    _, headers = login_as(client, "taro@example.com")
    unreachable = Settings(  # type: ignore[call-arg]
        _env_file=None, redis_url="redis://127.0.0.1:9/15"
    )
    app = client.app
    assert hasattr(app, "dependency_overrides")
    app.dependency_overrides[get_job_queue] = lambda: get_queue(unreachable)

    response = client.get("/jobs/any-job", headers=headers)

    assert response.status_code == 503
    assert response.json() == {"detail": "ジョブキューに接続できません"}


def test_openapi_contains_jobs() -> None:
    """T-10: OpenAPI に /jobs/{job_id} が載り、ログインが必要と示される。"""
    with TestClient(create_app()) as client:
        schema = client.get("/openapi.json").json()

    operation = schema["paths"]["/jobs/{job_id}"]["get"]
    assert operation["security"] == [{"OAuth2PasswordBearer": []}]
