"""AI 処理の進捗（Issue #70 の 1 本目）のテスト。

仕様書 docs/specs/processing.md §8 の T-01〜T-14 に対応する。
再実行（PROC-30〜PROC-43）は 2 本目の PR で確かめる。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.api.routes import conversations as conversations_routes
from app.core.config import Settings
from app.models.processing_step import ProcessingStep
from app.workers import processing as processing_module
from app.workers.tasks import summarize as summarize_task
from app.workers.tasks import transcribe as transcribe_task
from tests.auth_helpers import LoggedInUser, log_in_new_user

MET_AT = "2026-12-15T10:30:00+09:00"
M4A = b"\x00\x00\x00\x20ftypM4A " + b"\x00\x00\x00\x00M4A mp42isom" + b"dummy-m4a-body"


def _key() -> dict[str, str]:
    return {"Idempotency-Key": str(uuid4())}


def _conversation(client: TestClient, **body: object) -> int:
    response = client.post("/conversations", json={"met_at": MET_AT, **body}, headers=_key())
    assert response.status_code == 201, response.text
    created: int = response.json()["id"]
    return created


def _steps(client: TestClient, conversation_id: int) -> dict[str, dict[str, object]]:
    response = client.get(f"/conversations/{conversation_id}/processing")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["conversation_id"] == conversation_id
    steps: dict[str, dict[str, object]] = body["steps"]
    return steps


def _statuses(client: TestClient, conversation_id: int) -> dict[str, object]:
    return {name: step["status"] for name, step in _steps(client, conversation_id).items()}


@pytest.fixture
def card_conversation(auth_client: TestClient) -> int:
    """参加名刺が 1 枚で、録音を 1 本送る予定の会話。"""
    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    return _conversation(auth_client, participant_card_ids=[card_id], recording_count=1)


@pytest.fixture
def track_session(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """工程の状態を書くセッションを、テストのセッションに差し替える。

    app/workers/processing.py が自前で SessionLocal を開く理由（ジョブが
    rollback しても失敗の記録を残すため）は本体の docstring のとおり。
    テストでは、ジョブ本体と同じトランザクションから見えないと確かめられないので、
    ここも差し替える（各ジョブの worker_session と同じ考え方）。
    """

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(processing_module, "SessionLocal", session_factory)


@pytest.fixture
def quiet_queue(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    """ジョブを積む代わりに、渡された引数を記録する。"""
    calls: list[tuple[object, ...]] = []

    def fake(func: object, *args: object, **kwargs: object) -> object:
        calls.append(args)
        return SimpleNamespace(id="job-1")

    monkeypatch.setattr(conversations_routes, "enqueue", fake)
    return calls


# ================================================================ 受け付けと進行


def test_uploading_a_recording_queues_the_transcription(
    auth_client: TestClient,
    card_conversation: int,
    audio_storage: Settings,
    quiet_queue: list[tuple[object, ...]],
) -> None:
    """録音を送ると transcription が queued になること（T-01・PROC-10）。"""
    response = auth_client.post(
        f"/conversations/{card_conversation}/recordings",
        files={"file": ("a.bin", M4A, "application/octet-stream")},
        data={"position": "1"},
        headers=_key(),
    )

    assert response.status_code == 201, response.text
    steps = _steps(auth_client, card_conversation)
    assert steps["transcription"]["status"] == "queued"
    assert steps["transcription"]["attempt"] == 1
    assert steps["transcription"]["retryable"] is False
    # ジョブには試行番号が渡る（PROC-13）
    assert quiet_queue[-1][-1] == 1


def test_a_running_job_becomes_done(
    auth_client: TestClient,
    card_conversation: int,
    audio_storage: Settings,
    db_session: Session,
    job_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    quiet_queue: list[tuple[object, ...]],
    track_session: None,
) -> None:
    """ジョブが終わると done になること（T-02・PROC-11）。"""

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(transcribe_task, "SessionLocal", session_factory)
    settings = audio_storage.model_copy(update={"redis_url": job_settings.redis_url})
    monkeypatch.setattr(transcribe_task, "get_settings", lambda: settings)
    monkeypatch.setattr(transcribe_task, "_transcribe", lambda path: "本日はありがとうございました")
    monkeypatch.setattr(transcribe_task, "enqueue", lambda *a, **k: SimpleNamespace(id="x"))

    auth_client.post(
        f"/conversations/{card_conversation}/recordings",
        files={"file": ("a.bin", M4A, "application/octet-stream")},
        data={"position": "1"},
        headers=_key(),
    )
    transcribe_task.transcribe_conversation(card_conversation, 1, 1)

    steps = _steps(auth_client, card_conversation)
    assert steps["transcription"]["status"] == "done"
    # 要約は受け付け済み（文字起こしのジョブが積んだ）
    assert steps["summary"]["status"] == "queued"


def test_a_failing_job_becomes_failed_and_retryable(
    auth_client: TestClient,
    card_conversation: int,
    audio_storage: Settings,
    db_session: Session,
    job_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    quiet_queue: list[tuple[object, ...]],
    track_session: None,
) -> None:
    """ジョブが例外で終わると failed になり、retryable が true になること（T-03）。"""

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(transcribe_task, "SessionLocal", session_factory)
    settings = audio_storage.model_copy(update={"redis_url": job_settings.redis_url})
    monkeypatch.setattr(transcribe_task, "get_settings", lambda: settings)

    def broken(path: object) -> str:
        raise RuntimeError("文字起こしに失敗しました")

    monkeypatch.setattr(transcribe_task, "_transcribe", broken)

    auth_client.post(
        f"/conversations/{card_conversation}/recordings",
        files={"file": ("a.bin", M4A, "application/octet-stream")},
        data={"position": "1"},
        headers=_key(),
    )
    with pytest.raises(RuntimeError):
        transcribe_task.transcribe_conversation(card_conversation, 1, 1)

    steps = _steps(auth_client, card_conversation)
    assert steps["transcription"]["status"] == "failed"
    assert steps["transcription"]["retryable"] is True
    # 後ろの工程は前の工程の待ち（PROC-21）
    assert steps["summary"]["status"] == "blocked"


def test_a_failing_summary_does_not_change_the_transcription(
    auth_client: TestClient,
    card_conversation: int,
    db_session: Session,
    job_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    track_session: None,
) -> None:
    """要約が失敗しても、文字起こしの状態は変わらないこと（T-04・PROC-12）。"""

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(summarize_task, "SessionLocal", session_factory)
    monkeypatch.setattr(summarize_task, "get_settings", lambda: job_settings)

    def broken(transcript: str, *, settings: Settings | None = None) -> str:
        raise RuntimeError("要約に失敗しました")

    monkeypatch.setattr(summarize_task, "summarize_transcript", broken)

    # 文字起こしは手で入れて done 相当にする（PROC-24）
    auth_client.patch(
        f"/conversations/{card_conversation}",
        json={"transcript": "本日はありがとうございました"},
    )
    before = _steps(auth_client, card_conversation)["transcription"]["status"]
    with pytest.raises(RuntimeError):
        summarize_task.summarize_conversation(card_conversation, 1)

    after = _steps(auth_client, card_conversation)
    assert after["transcription"]["status"] == before


# ================================================================ 対象外と待ち


def test_a_note_only_conversation_skips_every_step(auth_client: TestClient) -> None:
    """メモだけの会話では、すべての工程が skipped になること（T-05・PROC-22）。

    終わらない「処理中」を出さないための要（提案の受け入れテスト 5）。
    """
    conversation_id = _conversation(auth_client, note="次回、資料を持参する。")

    assert _statuses(auth_client, conversation_id) == {
        "transcription": "skipped",
        "summary": "skipped",
        "pain_points": "skipped",
        "classification": "skipped",
    }


def test_waiting_for_recordings_is_blocked(auth_client: TestClient) -> None:
    """録音がそろっていない会話では transcription が blocked になること（T-06）。"""
    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    conversation_id = _conversation(auth_client, participant_card_ids=[card_id], recording_count=2)

    steps = _steps(auth_client, conversation_id)

    assert steps["transcription"]["status"] == "blocked"
    assert steps["transcription"]["attempt"] == 0
    assert steps["summary"]["status"] == "blocked"


def test_the_summary_is_blocked_without_a_transcript(auth_client: TestClient) -> None:
    """文字起こしが無い会話の summary は blocked になること（T-07）。"""
    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    conversation_id = _conversation(auth_client, participant_card_ids=[card_id], recording_count=1)

    assert _steps(auth_client, conversation_id)["summary"]["status"] == "blocked"


def test_a_handwritten_summary_counts_as_done(auth_client: TestClient) -> None:
    """手で入れた要約がある会話では summary が done になること（T-08・PROC-24）。"""
    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    conversation_id = _conversation(
        auth_client,
        participant_card_ids=[card_id],
        transcript="本日はありがとうございました",
        summary="- 在庫管理の仕組みを探している",
    )

    steps = _steps(auth_client, conversation_id)

    assert steps["transcription"]["status"] == "done"
    assert steps["summary"]["status"] == "done"
    # 後ろの工程は、材料はあるが受け付けていない（PROC-23）
    assert steps["pain_points"]["status"] == "blocked"
    assert steps["classification"]["status"] == "blocked"


def test_classification_is_skipped_without_participants(auth_client: TestClient) -> None:
    """参加名刺が無い会話では classification が skipped になること（T-09・PROC-22）。"""
    conversation_id = _conversation(
        auth_client,
        transcript="本日はありがとうございました",
        summary="- 在庫管理の仕組みを探している",
    )

    steps = _steps(auth_client, conversation_id)

    assert steps["classification"]["status"] == "skipped"
    # 課題の抽出は相手の名刺に関係ないので、対象外にはしない
    assert steps["pain_points"]["status"] == "blocked"


def test_untouched_steps_have_attempt_zero(auth_client: TestClient) -> None:
    """受け付けていない工程の attempt が 0 であること（T-10・PROC-06）。"""
    conversation_id = _conversation(auth_client, note="メモ")

    assert all(step["attempt"] == 0 for step in _steps(auth_client, conversation_id).values())


# ================================================================ 持ち主と副作用


def test_other_users_and_unknown_conversations_are_404(
    auth_client: TestClient, client: TestClient
) -> None:
    """他のユーザーの会話・存在しない会話は 404 になること（T-11）。"""
    conversation_id = _conversation(auth_client, note="メモ")
    other: LoggedInUser = log_in_new_user(client, "other-processing@example.com")

    theirs = auth_client.get(f"/conversations/{conversation_id}/processing", headers=other.headers)
    unknown = auth_client.get("/conversations/999999/processing")

    assert theirs.status_code == 404, theirs.text
    assert unknown.status_code == 404, unknown.text


def test_requires_login(auth_client: TestClient) -> None:
    """未ログインは 401 になること（T-12）。"""
    conversation_id = _conversation(auth_client, note="メモ")

    response = auth_client.get(
        f"/conversations/{conversation_id}/processing", headers={"Authorization": ""}
    )

    assert response.status_code == 401, response.text


def test_reading_does_not_change_the_state(auth_client: TestClient) -> None:
    """取得しても状態が変わらないこと（T-13・PROC-28）。"""
    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    conversation_id = _conversation(auth_client, participant_card_ids=[card_id], recording_count=1)

    first = _steps(auth_client, conversation_id)
    second = _steps(auth_client, conversation_id)

    assert first == second


def test_states_do_not_mix_between_conversations(
    auth_client: TestClient,
    card_conversation: int,
    audio_storage: Settings,
    quiet_queue: list[tuple[object, ...]],
) -> None:
    """他の会話の状態が混ざらないこと（T-14・PROC-03）。"""
    other_card = auth_client.post("/cards", json={"name": "佐藤花子"}).json()["id"]
    other_conversation = _conversation(
        auth_client, participant_card_ids=[other_card], recording_count=1
    )
    auth_client.post(
        f"/conversations/{card_conversation}/recordings",
        files={"file": ("a.bin", M4A, "application/octet-stream")},
        data={"position": "1"},
        headers=_key(),
    )

    assert _steps(auth_client, card_conversation)["transcription"]["status"] == "queued"
    assert _steps(auth_client, other_conversation)["transcription"]["status"] == "blocked"


# ================================================================ セルフレビューで足した確認


def test_rerecording_clears_the_later_steps(
    auth_client: TestClient,
    audio_storage: Settings,
    db_session: Session,
    quiet_queue: list[tuple[object, ...]],
) -> None:
    """録り直すと、後ろの工程の記録が消えること（T-15・PROC-11）。

    録り直しでは transcript と summary が空に戻る（AUD-04）。
    記録が残っていると「中身が無いのに done」になり、画面からやり直せない
    （セルフレビューで気づいた）。
    """
    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    conversation_id = auth_client.post(
        f"/cards/{card_id}/conversations", json={"met_at": MET_AT}
    ).json()["id"]
    auth_client.patch(
        f"/conversations/{conversation_id}",
        json={"transcript": "本日はありがとうございました", "summary": "- 在庫管理の話"},
    )
    # 要約まで終わった状態を作る
    db_session.add_all(
        [
            ProcessingStep(
                conversation_id=conversation_id, step="summary", status="done", attempt=1
            ),
            ProcessingStep(
                conversation_id=conversation_id, step="classification", status="done", attempt=1
            ),
        ]
    )
    db_session.flush()

    uploaded = auth_client.post(
        f"/conversations/{conversation_id}/audio",
        files={"file": ("a.bin", M4A, "application/octet-stream")},
    )

    assert uploaded.status_code == 200, uploaded.text
    steps = _steps(auth_client, conversation_id)
    assert steps["transcription"]["status"] == "queued"
    # 中身が無くなったので done のままにしない
    assert steps["summary"]["status"] == "blocked"
    assert steps["classification"]["status"] == "blocked"
    assert auth_client.get(f"/conversations/{conversation_id}").json()["summary"] is None


def test_a_failed_enqueue_leaves_the_step_retryable(
    auth_client: TestClient,
    card_conversation: int,
    audio_storage: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ジョブを積めなかったら failed（再実行可）になること（T-16・PROC-23）。

    queued のままにすると「誰も積んでいないのに待機中」になり、
    画面は待ち続けて再実行もできない（セルフレビューで気づいた）。
    """

    def broken(*args: object, **kwargs: object) -> object:
        raise RedisError("redis down")

    monkeypatch.setattr(conversations_routes, "enqueue", broken)

    response = auth_client.post(
        f"/conversations/{card_conversation}/recordings",
        files={"file": ("a.bin", M4A, "application/octet-stream")},
        data={"position": "1"},
        headers=_key(),
    )

    assert response.status_code == 503, response.text
    steps = _steps(auth_client, card_conversation)
    assert steps["transcription"]["status"] == "failed"
    assert steps["transcription"]["retryable"] is True
