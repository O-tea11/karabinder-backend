"""名刺画像の OCR のジョブと GET /cards/{card_id}/ocr のテスト。

仕様書 docs/specs/card-ocr.md §7 の T-06〜T-13 に対応する。

YomiToku は使わない。OCR エンジンを、決まった行を返す偽物に差し替える（OCR-10）。
本物の RustFS（テスト用のバケット）と Redis（DB 15）に接続し、
worker はテストの中で SimpleWorker をバーストモードで動かす（tests/test_jobs.py と同じ）。
"""

import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from rq import SimpleWorker
from sqlalchemy.orm import Session

from app.api.deps import get_job_queue
from app.core.config import Settings
from app.models.card import Card
from app.ocr.engine import OcrLine
from app.workers import queue as job_queue
from app.workers.tasks import ocr as ocr_task
from tests.auth_helpers import log_in_new_user

PNG = b"\x89PNG\r\n\x1a\n" + b"dummy-png-body"
JPEG = b"\xff\xd8\xff\xe0" + b"dummy-jpeg-body"

# 偽物のエンジンが返す行（架空の名刺）
FAKE_LINES = [
    OcrLine(text="株式会社サンプル商事", top=60, left=60, height=28),
    OcrLine(text="課長", top=156, left=60, height=24),
    OcrLine(text="見本 太郎", top=239, left=60, height=51),
    OcrLine(text="TEL 03-1234-5678", top=386, left=60, height=21),
    OcrLine(text="taro.mihon@example.com", top=427, left=60, height=22),
]

pytestmark = pytest.mark.usefixtures("image_storage", "job_settings")


class FakeEngine:
    """決まった行を返す OCR エンジン。読んだ画像を記録する。

    OcrEngine を継承していないが、read を持っているので OcrEngine として渡せる
    （Protocol による構造的部分型。docs/12-card-ocr.md §4）。
    """

    def __init__(
        self,
        lines: list[OcrLine] | None = None,
        on_read: Callable[[bytes], None] | None = None,
    ) -> None:
        self.lines = FAKE_LINES if lines is None else lines
        self.on_read = on_read
        self.images: list[bytes] = []

    def read(self, image: bytes) -> list[OcrLine]:
        self.images.append(image)
        if self.on_read is not None:
            self.on_read(image)
        return self.lines


@pytest.fixture
def engine(
    monkeypatch: pytest.MonkeyPatch, db_session: Session, image_storage: Settings
) -> FakeEngine:
    """ジョブが使う OCR エンジン・DB のセッション・ストレージを、テスト用に差し替える。

    SimpleWorker はジョブを同じプロセスの中で実行するので、monkeypatch がジョブにも効く。
    DB は、テストのトランザクションの中にある db_session を使う
    （別の接続を開くと、テストで作った未確定の名刺が見えない）。
    """
    fake = FakeEngine()

    @contextmanager
    def test_session() -> Iterator[Session]:
        yield db_session  # 閉じない（テストが終わったら conftest が巻き戻す）

    monkeypatch.setattr(ocr_task, "get_ocr_engine", lambda: fake)
    monkeypatch.setattr(ocr_task, "open_session", test_session)
    monkeypatch.setattr(ocr_task, "get_storage_settings", lambda: image_storage)
    return fake


def run_worker(job_settings: Settings) -> None:
    queue = job_queue.get_queue(job_settings)
    SimpleWorker([queue], connection=job_queue.get_redis(job_settings)).work(burst=True)


def _create_card(client: TestClient, headers: dict[str, str] | None = None) -> int:
    response = client.post("/cards", json={"name": "仮の名前"}, headers=headers)
    assert response.status_code == 201, response.text
    card_id: int = response.json()["id"]
    return card_id


def _upload(
    client: TestClient, card_id: int, data: bytes = PNG, headers: dict[str, str] | None = None
) -> None:
    response = client.post(
        f"/cards/{card_id}/image", files={"file": ("card", data, "image/png")}, headers=headers
    )
    assert response.status_code == 200, response.text


def _card(db_session: Session, card_id: int) -> Card:
    db_session.expire_all()
    card = db_session.get(Card, card_id)
    assert card is not None
    return card


# ================================================================ T-06 ジョブを積む


def test_upload_enqueues_ocr_job(
    auth_client: TestClient, db_session: Session, job_settings: Settings
) -> None:
    card_id = _create_card(auth_client)

    _upload(auth_client, card_id)

    card = _card(db_session, card_id)
    assert card.ocr_status == "queued"
    assert card.ocr_job_id is not None
    assert card.ocr_draft is None
    job = job_queue.fetch_job(card.ocr_job_id, settings=job_settings)
    assert job is not None
    assert job.func_name == "app.workers.tasks.ocr.run_card_ocr"
    assert job.args == (card_id, card.ocr_job_id)
    assert job.meta["user_id"] == card.owner_id


# ================================================================ T-07 実行すると下書きができる


def test_job_saves_draft_without_touching_card(
    auth_client: TestClient, db_session: Session, job_settings: Settings, engine: FakeEngine
) -> None:
    card_id = _create_card(auth_client)
    _upload(auth_client, card_id, PNG)

    run_worker(job_settings)

    card = _card(db_session, card_id)
    assert card.ocr_status == "done"
    assert card.ocr_draft is not None
    assert card.ocr_draft["name"] == "見本 太郎"
    assert card.ocr_draft["phone"] == "+81312345678"
    # ストレージに保存された画像を読んでいる
    assert engine.images == [PNG]
    # 名刺の項目は変えない（下書きとして返すだけ。OCR-19）
    assert card.name == "仮の名前"
    assert card.company is None


# ================================================================ T-08 失敗


def test_job_failure_marks_failed(
    auth_client: TestClient, db_session: Session, job_settings: Settings, engine: FakeEngine
) -> None:
    def boom(image: bytes) -> None:
        raise RuntimeError("読み取りに失敗: 山田 太郎 090-0000-0000")

    engine.on_read = boom
    card_id = _create_card(auth_client)
    _upload(auth_client, card_id)

    run_worker(job_settings)

    card = _card(db_session, card_id)
    assert card.ocr_status == "failed"
    assert card.ocr_draft is None
    assert card.ocr_job_id is not None
    job = job_queue.fetch_job(card.ocr_job_id, settings=job_settings)
    assert job is not None
    assert job_queue.public_status(job.get_status()) == "failed"


# ================================================================ T-09 古いジョブ


def test_old_job_does_not_overwrite_new_one(
    auth_client: TestClient, db_session: Session, job_settings: Settings, engine: FakeEngine
) -> None:
    """撮り直した後に古いジョブが実行されても、新しいジョブの結果を上書きしない。"""
    card_id = _create_card(auth_client)
    _upload(auth_client, card_id, PNG)  # 古いジョブ
    _upload(auth_client, card_id, JPEG)  # 撮り直し（新しいジョブ）
    new_job_id = _card(db_session, card_id).ocr_job_id

    run_worker(job_settings)  # 古い順に 2 つとも実行される

    card = _card(db_session, card_id)
    assert card.ocr_job_id == new_job_id
    assert card.ocr_status == "done"
    # 古いジョブは何もせずに終わるので、OCR したのは新しい画像の 1 回だけ
    assert engine.images == [JPEG]


def test_job_does_not_write_if_reuploaded_while_running(
    auth_client: TestClient, db_session: Session, job_settings: Settings, engine: FakeEngine
) -> None:
    """OCR の途中で撮り直しが起きたら、結果を書き込まない（書き込む直前に確かめる）。"""
    card_id = _create_card(auth_client)
    _upload(auth_client, card_id)

    def reupload_during_ocr(image: bytes) -> None:
        # OCR の最中に、別のリクエストが撮り直して新しいジョブ ID を記録した状況を作る
        card = db_session.get(Card, card_id)
        assert card is not None
        card.ocr_job_id = "newer-job"
        card.ocr_status = "queued"
        db_session.commit()

    engine.on_read = reupload_during_ocr

    run_worker(job_settings)

    card = _card(db_session, card_id)
    assert card.ocr_job_id == "newer-job"
    assert card.ocr_status == "queued"
    assert card.ocr_draft is None


# ================================================================ T-10 Redis に接続できない


def test_upload_when_queue_is_down_marks_failed(
    auth_client: TestClient, db_session: Session
) -> None:
    unreachable = Settings(  # type: ignore[call-arg]
        _env_file=None, redis_url="redis://127.0.0.1:9/15"
    )
    app = auth_client.app
    assert hasattr(app, "dependency_overrides")
    app.dependency_overrides[get_job_queue] = lambda: job_queue.get_queue(unreachable)
    card_id = _create_card(auth_client)

    response = auth_client.post(
        f"/cards/{card_id}/image", files={"file": ("card", PNG, "image/png")}
    )

    # 画像の保存は成功しているので 200（OCR-06）
    assert response.status_code == 200
    assert response.json()["image_url"] == f"/cards/{card_id}/image"
    assert _card(db_session, card_id).ocr_status == "failed"


# ================================================================ T-11 GET /cards/{id}/ocr


def test_get_ocr_returns_status_and_draft(
    auth_client: TestClient, job_settings: Settings, engine: FakeEngine
) -> None:
    card_id = _create_card(auth_client)
    _upload(auth_client, card_id)

    queued = auth_client.get(f"/cards/{card_id}/ocr")
    run_worker(job_settings)
    done = auth_client.get(f"/cards/{card_id}/ocr")

    assert queued.status_code == 200
    assert queued.json() == {"status": "queued", "draft": None}
    assert done.status_code == 200
    assert done.json() == {
        "status": "done",
        "draft": {
            "name": "見本 太郎",
            "company": "株式会社サンプル商事",
            "department": None,
            "job_title": "課長",
            "phone": "+81312345678",
            "email": "taro.mihon@example.com",
            "lines": [
                "株式会社サンプル商事",
                "課長",
                "見本 太郎",
                "TEL 03-1234-5678",
                "taro.mihon@example.com",
            ],
        },
    }


def test_get_ocr_failed_hides_reason(
    auth_client: TestClient, job_settings: Settings, engine: FakeEngine
) -> None:
    def boom(image: bytes) -> None:
        raise RuntimeError("読み取りに失敗: 山田 太郎 090-0000-0000")

    engine.on_read = boom
    card_id = _create_card(auth_client)
    _upload(auth_client, card_id)
    run_worker(job_settings)

    response = auth_client.get(f"/cards/{card_id}/ocr")

    assert response.json() == {"status": "failed", "draft": None}
    assert "山田" not in response.text


def test_get_ocr_without_ocr_is_404(auth_client: TestClient) -> None:
    card_id = _create_card(auth_client)

    response = auth_client.get(f"/cards/{card_id}/ocr")

    assert response.status_code == 404
    assert response.json() == {"detail": "OCR の結果がありません"}


def test_get_ocr_of_other_users_card_is_404(auth_client: TestClient, client: TestClient) -> None:
    other = log_in_new_user(client, "other@example.com")
    theirs = _create_card(auth_client, headers=other.headers)
    _upload(auth_client, theirs, headers=other.headers)

    response = auth_client.get(f"/cards/{theirs}/ocr")

    assert response.status_code == 404
    assert response.json() == {"detail": f"名刺が見つかりません (id={theirs})"}


def test_get_ocr_requires_login(client: TestClient) -> None:
    assert client.get("/cards/1/ocr").status_code == 401


# ================================================================ T-12 OpenAPI


def test_openapi_contains_ocr_endpoint(client: TestClient) -> None:
    operation = client.get("/openapi.json").json()["paths"]["/cards/{card_id}/ocr"]["get"]

    assert operation["security"] == [{"OAuth2PasswordBearer": []}]


# ================================================================ T-13 YomiToku を先に読まない


def test_app_and_worker_do_not_import_yomitoku_on_load() -> None:
    """ocr を入れていない環境でも、アプリと worker を読み込めること（OCR-02）。

    別のプロセスで読み込む理由:
        このテストのプロセスでは、他のテストがすでに色々なモジュールを
        読み込んでいるので、「読み込んだだけで YomiToku が import されるか」を
        正しく確かめられない。まっさらなプロセスで確かめる。
    """
    code = (
        "import sys; import app.main, app.workers.__main__, app.workers.tasks.ocr; "
        "print('yomitoku' in sys.modules, 'torch' in sys.modules)"
    )
    repository_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        cwd=repository_root,
    )

    assert result.stdout.strip() == "False False"
