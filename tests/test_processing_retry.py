"""工程の再実行（Issue #70 の 2 本目）のテスト。

仕様書 docs/specs/processing.md の PROC-30〜PROC-43 に対応する。
状態の取得（PROC-01〜PROC-29）は tests/test_processing_status.py で確かめる。
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.api.routes import cards as cards_routes
from app.api.routes import conversations as conversations_routes
from app.models.card import Card
from app.models.processing_step import ProcessingStep
from tests.auth_helpers import LoggedInUser, log_in_new_user

MET_AT = "2026-12-15T10:30:00+09:00"
JPEG = b"\xff\xd8\xff\xe0" + b"dummy-jpeg-body"


def _key() -> dict[str, str]:
    """新しい冪等キー（#68。PROC-30・PROC-40 で必須）。"""
    return {"Idempotency-Key": str(uuid4())}


@pytest.fixture
def quiet_queue(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    """ジョブを積む代わりに、渡された引数を記録する（会話の工程の側）。"""
    calls: list[tuple[object, ...]] = []

    def fake(func: object, *args: object, **kwargs: object) -> object:
        calls.append(args)
        return SimpleNamespace(id="job-1")

    monkeypatch.setattr(conversations_routes, "enqueue", fake)
    return calls


@pytest.fixture
def failed_summary(auth_client: TestClient, db_session: Session) -> int:
    """文字起こしは done、要約は failed の会話を用意する。"""
    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    conversation_id = auth_client.post(
        f"/cards/{card_id}/conversations", json={"met_at": MET_AT}
    ).json()["id"]
    auth_client.patch(
        f"/conversations/{conversation_id}",
        json={"transcript": "本日はありがとうございました"},
    )
    db_session.add_all(
        [
            ProcessingStep(
                conversation_id=conversation_id, step="transcription", status="done", attempt=1
            ),
            ProcessingStep(
                conversation_id=conversation_id, step="summary", status="failed", attempt=1
            ),
        ]
    )
    db_session.flush()
    return int(conversation_id)


def _retry(
    client: TestClient,
    conversation_id: int,
    *,
    step: str = "summary",
    expected_attempt: int = 1,
    headers: dict[str, str] | None = None,
) -> object:
    return client.post(
        f"/conversations/{conversation_id}/processing/retry",
        json={"step": step, "expected_attempt": expected_attempt},
        headers=headers if headers is not None else _key(),
    )


def _steps(client: TestClient, conversation_id: int) -> dict[str, dict[str, object]]:
    response = client.get(f"/conversations/{conversation_id}/processing")
    assert response.status_code == 200, response.text
    steps: dict[str, dict[str, object]] = response.json()["steps"]
    return steps


# ================================================================ 会話の工程


def test_retrying_a_failed_step_queues_it_again(
    auth_client: TestClient, failed_summary: int, quiet_queue: list[tuple[object, ...]]
) -> None:
    """失敗した工程をやり直すと 202 で queued になること（PROC-30・PROC-31）。"""
    response = _retry(auth_client, failed_summary)

    assert response.status_code == 202, response.text  # type: ignore[attr-defined]
    steps = response.json()["steps"]  # type: ignore[attr-defined]
    assert steps["summary"]["status"] == "queued"
    assert steps["summary"]["attempt"] == 2
    # 前の工程はそのまま（PROC-34）
    assert steps["transcription"]["status"] == "done"
    assert steps["transcription"]["attempt"] == 1
    # 積まれたのは要約だけで、試行番号 2 が渡る（PROC-13）
    assert len(quiet_queue) == 1
    assert quiet_queue[0] == (failed_summary, quiet_queue[0][1], 2)


def test_a_stale_expected_attempt_is_409(
    auth_client: TestClient, failed_summary: int, quiet_queue: list[tuple[object, ...]]
) -> None:
    """試行番号が古いと 409 になり、何も積まないこと（PROC-32）。"""
    assert _retry(auth_client, failed_summary).status_code == 202  # type: ignore[attr-defined]

    again = _retry(auth_client, failed_summary, expected_attempt=1)

    assert again.status_code == 409, again.text  # type: ignore[attr-defined]
    assert len(quiet_queue) == 1, "2 回目は積まれない"


def test_retrying_a_queued_step_is_409(
    auth_client: TestClient, failed_summary: int, quiet_queue: list[tuple[object, ...]]
) -> None:
    """動いている工程は 409 になること（PROC-32）。

    連打しても重複して積まれない（提案の受け入れテスト 2）。
    """
    assert _retry(auth_client, failed_summary).status_code == 202  # type: ignore[attr-defined]

    # いまは queued（attempt は 2）
    again = _retry(auth_client, failed_summary, expected_attempt=2)

    assert again.status_code == 409, again.text  # type: ignore[attr-defined]
    assert len(quiet_queue) == 1


def test_retrying_a_done_step_is_409(
    auth_client: TestClient, failed_summary: int, quiet_queue: list[tuple[object, ...]]
) -> None:
    """完了している工程は 409 になること（PROC-32）。"""
    response = _retry(auth_client, failed_summary, step="transcription", expected_attempt=1)

    assert response.status_code == 409, response.text  # type: ignore[attr-defined]
    assert quiet_queue == []


def test_retrying_a_blocked_step_is_409(
    auth_client: TestClient, failed_summary: int, quiet_queue: list[tuple[object, ...]]
) -> None:
    """前の工程が終わっていない工程は 409 になること（PROC-32）。"""
    response = _retry(auth_client, failed_summary, step="pain_points", expected_attempt=0)

    assert response.status_code == 409, response.text  # type: ignore[attr-defined]
    assert quiet_queue == []


def test_the_idempotency_key_is_required(auth_client: TestClient, failed_summary: int) -> None:
    """Idempotency-Key が無ければ 422 になること（PROC-30）。"""
    response = auth_client.post(
        f"/conversations/{failed_summary}/processing/retry",
        json={"step": "summary", "expected_attempt": 1},
    )

    assert response.status_code == 422, response.text


def test_an_unknown_step_is_422(auth_client: TestClient, failed_summary: int) -> None:
    """知らない工程名は 422 になること（PROC-01）。"""
    response = _retry(auth_client, failed_summary, step="translation")

    assert response.status_code == 422, response.text  # type: ignore[attr-defined]


def test_a_failed_enqueue_keeps_it_retryable(
    auth_client: TestClient, failed_summary: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ジョブを積めなければ 503 で、failed のまま再受付できること（PROC-33）。"""

    def broken(*args: object, **kwargs: object) -> object:
        raise RedisError("redis down")

    monkeypatch.setattr(conversations_routes, "enqueue", broken)

    response = _retry(auth_client, failed_summary)

    assert response.status_code == 503, response.text  # type: ignore[attr-defined]
    steps = _steps(auth_client, failed_summary)
    assert steps["summary"]["status"] == "failed"
    assert steps["summary"]["retryable"] is True


def test_other_users_conversation_is_404(
    auth_client: TestClient, client: TestClient, failed_summary: int
) -> None:
    """他のユーザーの会話は 404 になること（PROC-26）。"""
    other: LoggedInUser = log_in_new_user(client, "other-retry@example.com")

    response = _retry(auth_client, failed_summary, headers={**_key(), **other.headers})

    assert response.status_code == 404, response.text  # type: ignore[attr-defined]


# ================================================================ OCR


@pytest.fixture
def failed_ocr(auth_client: TestClient, db_session: Session) -> int:
    """画像があり、OCR が失敗している名刺を用意する。"""
    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    card = db_session.get(Card, card_id)
    assert card is not None
    card.image_key = f"cards/{card_id}/image"
    card.ocr_status = "failed"
    db_session.flush()
    return int(card_id)


@pytest.fixture
def quiet_card_queue(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    """名刺側のジョブを積む代わりに、引数を記録する。"""
    calls: list[tuple[object, ...]] = []

    def fake(func: object, *args: object, **kwargs: object) -> object:
        calls.append(args)
        return SimpleNamespace(id="job-1")

    monkeypatch.setattr(cards_routes, "enqueue", fake)
    return calls


def test_retrying_a_failed_ocr_queues_it(
    auth_client: TestClient, failed_ocr: int, quiet_card_queue: list[tuple[object, ...]]
) -> None:
    """失敗した OCR をやり直せること（PROC-40〜PROC-43）。画像の再送は要らない。"""
    response = auth_client.post(f"/cards/{failed_ocr}/ocr/retry", headers=_key())

    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"
    assert len(quiet_card_queue) == 1


def test_retrying_without_an_image_is_409(
    auth_client: TestClient, quiet_card_queue: list[tuple[object, ...]]
) -> None:
    """画像が無い名刺では 409 になること（PROC-41）。"""
    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]

    response = auth_client.post(f"/cards/{card_id}/ocr/retry", headers=_key())

    assert response.status_code == 409, response.text
    assert quiet_card_queue == []


def test_retrying_a_done_ocr_is_409(
    auth_client: TestClient,
    failed_ocr: int,
    db_session: Session,
    quiet_card_queue: list[tuple[object, ...]],
) -> None:
    """完了している OCR は 409 になること（PROC-41）。"""
    card = db_session.get(Card, failed_ocr)
    assert card is not None
    card.ocr_status = "done"
    db_session.flush()

    response = auth_client.post(f"/cards/{failed_ocr}/ocr/retry", headers=_key())

    assert response.status_code == 409, response.text
    assert quiet_card_queue == []


def test_the_ocr_retry_requires_a_key(auth_client: TestClient, failed_ocr: int) -> None:
    """Idempotency-Key が無ければ 422 になること（PROC-40）。"""
    response = auth_client.post(f"/cards/{failed_ocr}/ocr/retry")

    assert response.status_code == 422, response.text


def test_another_users_card_is_404(
    auth_client: TestClient, client: TestClient, failed_ocr: int
) -> None:
    """他のユーザーの名刺は 404 になること（提案の受け入れテスト 4）。"""
    other: LoggedInUser = log_in_new_user(client, "other-ocr-retry@example.com")

    response = auth_client.post(
        f"/cards/{failed_ocr}/ocr/retry", headers={**_key(), **other.headers}
    )

    assert response.status_code == 404, response.text


# ================================================================ セルフレビューで足した確認


def test_resending_a_retry_returns_the_same_shape(
    auth_client: TestClient, failed_summary: int, quiet_queue: list[tuple[object, ...]]
) -> None:
    """同じキーの再送でも、工程の状態の形で返ること（T-30・PROC-31）。

    冪等キーの再送は「作られたものを ID から読み直す」仕組み（IDEM-16）なので、
    kind を "conversation" にしていたときは ConversationRead が返っていた
    （セルフレビューで気づいた）。キーを必須にした意味が無くなる。
    """
    headers = _key()

    first = _retry(auth_client, failed_summary, headers=headers)
    second = _retry(auth_client, failed_summary, headers=headers)

    assert first.status_code == 202, first.text  # type: ignore[attr-defined]
    assert second.status_code == 202, second.text  # type: ignore[attr-defined]
    assert set(second.json()) == {"conversation_id", "steps"}  # type: ignore[attr-defined]
    assert second.json()["steps"]["summary"]["status"] == "queued"  # type: ignore[attr-defined]
    # 積まれるのは 1 回だけ
    assert len(quiet_queue) == 1


def test_resending_an_ocr_retry_returns_the_ocr_state(
    auth_client: TestClient, failed_ocr: int, quiet_card_queue: list[tuple[object, ...]]
) -> None:
    """OCR の再試行も、同じキーの再送で OCR の状態の形で返ること（T-31・PROC-42）。"""
    headers = _key()

    first = auth_client.post(f"/cards/{failed_ocr}/ocr/retry", headers=headers)
    second = auth_client.post(f"/cards/{failed_ocr}/ocr/retry", headers=headers)

    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert set(second.json()) == {"status", "draft"}
    assert len(quiet_card_queue) == 1


def test_an_ocr_retry_that_cannot_be_queued_is_503(
    auth_client: TestClient, failed_ocr: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OCR の再試行で積めなければ 503 になること（T-32・PROC-33 と揃える）。

    202 を返すと、何も動いていないのにクライアントがポーリングを始める
    （セルフレビューで気づいた）。
    """

    def broken(*args: object, **kwargs: object) -> object:
        raise RedisError("redis down")

    monkeypatch.setattr(cards_routes, "enqueue", broken)

    response = auth_client.post(f"/cards/{failed_ocr}/ocr/retry", headers=_key())

    assert response.status_code == 503, response.text
    # 失敗のままなので、もう一度やり直せる
    assert auth_client.get(f"/cards/{failed_ocr}/ocr").json()["status"] == "failed"
