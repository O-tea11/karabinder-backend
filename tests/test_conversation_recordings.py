"""複数の録音（Issue #69 の 2 本目）のテスト。

仕様書 docs/specs/conversation-notes-recordings.md の REC-09〜REC-19・REC-30〜REC-39 に対応する。

本物の RustFS（ストレージ）に接続するテストには audio_storage を付ける。
検証だけで終わるテスト（409・422・415）には付けない。
ストレージに触れる前に終わるので、RustFS が無い環境でも動かせる
（tests/test_conversation_audio.py と同じ方針）。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy.orm import Session

from app.api.deps import get_storage_settings
from app.api.routes import conversations as conversations_routes
from app.core.config import Settings
from app.workers.tasks import transcribe as transcribe_task
from tests.auth_helpers import LoggedInUser, log_in_new_user

MET_AT = "2026-12-15T10:30:00+09:00"

# 中身で種類を判定するので、先頭だけ本物に合わせたダミーで足りる（AUD-09）
M4A = b"\x00\x00\x00\x20ftypM4A " + b"\x00\x00\x00\x00M4A mp42isom" + b"dummy-m4a-body"
MP3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"dummy-mp3-body"
JPEG = b"\xff\xd8\xff\xe0" + b"dummy-jpeg-body"


def _key() -> dict[str, str]:
    """新しい冪等キー（#68。REC-31 で必須）。"""
    return {"Idempotency-Key": str(uuid4())}


def _conversation(client: TestClient, *, recording_count: int) -> int:
    """録音の予定本数つきの会話を作る。"""
    response = client.post(
        "/conversations",
        json={"met_at": MET_AT, "recording_count": recording_count},
        headers=_key(),
    )
    assert response.status_code == 201, response.text
    created: int = response.json()["id"]
    return created


def _upload(
    client: TestClient,
    conversation_id: int,
    *,
    position: int,
    data: bytes = M4A,
    headers: dict[str, str] | None = None,
) -> Response:
    return client.post(
        f"/conversations/{conversation_id}/recordings",
        files={"file": ("recording.bin", data, "application/octet-stream")},
        data={"position": str(position)},
        headers=headers if headers is not None else _key(),
    )


@pytest.fixture
def no_transcription(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """文字起こしのジョブを積む代わりに、積まれた会話 ID を記録する。

    差し替える先を app.api.routes.conversations.enqueue にしている理由:
        from ... import で取り込んだ名前は、取り込んだ側に束縛される
        （tests/test_draft_message.py の fake_chat と同じ）。
    """
    enqueued: list[int] = []

    def fake(func: object, *args: object, **kwargs: object) -> object:
        enqueued.append(int(str(args[0])))
        return SimpleNamespace(id="job-1")

    monkeypatch.setattr(conversations_routes, "enqueue", fake)
    return enqueued


# ================================================================ アップロード


def test_two_recordings_are_kept_in_position_order(
    auth_client: TestClient, audio_storage: Settings, no_transcription: list[int]
) -> None:
    """2 本目を先に送っても、位置の順に並ぶこと（REC-38）。"""
    conversation_id = _conversation(auth_client, recording_count=2)

    second = _upload(auth_client, conversation_id, position=2)
    first = _upload(auth_client, conversation_id, position=1, data=MP3)

    assert second.status_code == 201, second.text
    assert first.status_code == 201, first.text
    body = auth_client.get(f"/conversations/{conversation_id}").json()
    assert [r["position"] for r in body["recordings"]] == [1, 2]
    assert body["recordings"][0]["id"] == first.json()["id"]
    assert body["recording_count"] == 2
    # 新方式では会話直下の audio_url は null（REC-38）
    assert body["audio_url"] is None
    assert body["recordings"][0]["audio_url"] == (
        f"/conversations/{conversation_id}/recordings/{first.json()['id']}"
    )


def test_each_recording_can_be_fetched(
    auth_client: TestClient, audio_storage: Settings, no_transcription: list[int]
) -> None:
    """録音 1 本ずつを取得できること（REC-37）。"""
    conversation_id = _conversation(auth_client, recording_count=1)
    uploaded = _upload(auth_client, conversation_id, position=1)

    response = auth_client.get(
        f"/conversations/{conversation_id}/recordings/{uploaded.json()['id']}"
    )

    assert response.status_code == 200, response.text
    assert response.content == M4A
    assert response.headers["content-type"] == "audio/mp4"
    assert response.headers["cache-control"] == "private, no-cache"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_a_recording_of_another_conversation_is_404(
    auth_client: TestClient, audio_storage: Settings, no_transcription: list[int]
) -> None:
    """別の会話の録音 ID を指定すると 404 になること（REC-37）。"""
    first_conversation = _conversation(auth_client, recording_count=1)
    other_conversation = _conversation(auth_client, recording_count=1)
    uploaded = _upload(auth_client, first_conversation, position=1)

    response = auth_client.get(
        f"/conversations/{other_conversation}/recordings/{uploaded.json()['id']}"
    )

    assert response.status_code == 404, response.text


def test_another_users_recording_is_404(
    auth_client: TestClient,
    client: TestClient,
    audio_storage: Settings,
    no_transcription: list[int],
) -> None:
    """他のユーザーからは、録音も会話も見えないこと（REC-37）。"""
    conversation_id = _conversation(auth_client, recording_count=1)
    uploaded = _upload(auth_client, conversation_id, position=1)
    other: LoggedInUser = log_in_new_user(client, "other-recordings@example.com")

    response = auth_client.get(
        f"/conversations/{conversation_id}/recordings/{uploaded.json()['id']}",
        headers=other.headers,
    )

    assert response.status_code == 404, response.text


# ================================================================ 位置と重複


def test_a_position_out_of_range_is_422(auth_client: TestClient) -> None:
    """位置が 1〜予定数の範囲外なら 422 になること（REC-33）。"""
    conversation_id = _conversation(auth_client, recording_count=2)

    too_large = _upload(auth_client, conversation_id, position=3)
    zero = _upload(auth_client, conversation_id, position=0)

    assert too_large.status_code == 422, too_large.text
    assert zero.status_code == 422, zero.text


def test_a_taken_position_with_another_key_is_409(
    auth_client: TestClient, audio_storage: Settings, no_transcription: list[int]
) -> None:
    """埋まっている位置へ別のキーで送ると 409 になること（REC-34）。"""
    conversation_id = _conversation(auth_client, recording_count=2)
    first = _upload(auth_client, conversation_id, position=1)

    again = _upload(auth_client, conversation_id, position=1, data=MP3)

    assert again.status_code == 409, again.text
    body = auth_client.get(f"/conversations/{conversation_id}").json()
    assert [r["id"] for r in body["recordings"]] == [first.json()["id"]]


def test_resending_with_the_same_key_returns_the_first_recording(
    auth_client: TestClient, audio_storage: Settings, no_transcription: list[int]
) -> None:
    """同じキーの再送は、初回の録音 ID を返すこと（REC-34・IDEM-16）。"""
    conversation_id = _conversation(auth_client, recording_count=2)
    headers = _key()

    first = _upload(auth_client, conversation_id, position=1, headers=headers)
    second = _upload(auth_client, conversation_id, position=1, headers=headers)

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert second.json()["id"] == first.json()["id"]
    assert len(auth_client.get(f"/conversations/{conversation_id}").json()["recordings"]) == 1


def test_the_idempotency_key_is_required(auth_client: TestClient) -> None:
    """Idempotency-Key が無ければ 422 になること（REC-31）。"""
    conversation_id = _conversation(auth_client, recording_count=1)

    response = auth_client.post(
        f"/conversations/{conversation_id}/recordings",
        files={"file": ("recording.bin", M4A, "application/octet-stream")},
        data={"position": "1"},
    )

    assert response.status_code == 422, response.text


# ================================================================ 旧方式との棲み分け


def test_recordings_are_refused_for_a_legacy_conversation(auth_client: TestClient) -> None:
    """旧方式の会話（recording_count が 0）への登録は 409 になること（REC-35）。"""
    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    legacy = auth_client.post(f"/cards/{card_id}/conversations", json={"met_at": MET_AT}).json()

    response = _upload(auth_client, legacy["id"], position=1)

    assert response.status_code == 409, response.text
    assert legacy["recording_count"] == 0
    assert legacy["recordings"] == []


def test_the_legacy_audio_upload_is_refused_for_a_new_conversation(
    auth_client: TestClient,
) -> None:
    """新方式の会話への旧 POST /audio は 409 になること（REC-36）。"""
    conversation_id = _conversation(auth_client, recording_count=2)

    response = auth_client.post(
        f"/conversations/{conversation_id}/audio",
        files={"file": ("recording.bin", M4A, "application/octet-stream")},
    )

    assert response.status_code == 409, response.text


def test_the_format_is_checked_per_recording(auth_client: TestClient) -> None:
    """録音ごとに形式を確かめること（REC-32・AUD-09）。"""
    conversation_id = _conversation(auth_client, recording_count=1)

    response = _upload(auth_client, conversation_id, position=1, data=JPEG)

    assert response.status_code == 415, response.text


def test_an_empty_recording_is_422(auth_client: TestClient) -> None:
    """空のファイルは 422 になること（REC-32・AUD-11）。"""
    conversation_id = _conversation(auth_client, recording_count=1)

    response = _upload(auth_client, conversation_id, position=1, data=b"")

    assert response.status_code == 422, response.text


# ================================================================ 文字起こしの開始


def test_transcription_starts_only_when_all_recordings_arrived(
    auth_client: TestClient, audio_storage: Settings, no_transcription: list[int]
) -> None:
    """全部そろったときに 1 回だけ文字起こしを積むこと（REC-39）。"""
    conversation_id = _conversation(auth_client, recording_count=2)

    _upload(auth_client, conversation_id, position=1)
    assert no_transcription == [], "1 本目では積まない"

    _upload(auth_client, conversation_id, position=2)

    assert no_transcription == [conversation_id]


def test_the_transcript_joins_the_recordings_in_order(
    auth_client: TestClient,
    audio_storage: Settings,
    db_session: Session,
    job_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    no_transcription: list[int],
) -> None:
    """文字起こしが位置の順につながること（REC-39）。

    faster-whisper は呼ばず、録音のバイト列から決まった文字を返すものに差し替える。
    確かめたいのは「順番につなぐこと」なので、中身の認識は要らない。
    """

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(transcribe_task, "SessionLocal", session_factory)
    # ジョブは依存関係を持たず自分で get_settings() を呼ぶので、
    # テスト用のバケットと Redis を合わせた設定に差し替える（test_transcription.py と同じ）
    settings = audio_storage.model_copy(update={"redis_url": job_settings.redis_url})
    monkeypatch.setattr(transcribe_task, "get_settings", lambda: settings)
    monkeypatch.setattr(
        transcribe_task,
        "_transcribe",
        lambda path: "1 本目の話" if path.read_bytes() == M4A else "2 本目の話",
    )
    # 要約のジョブは積ませない（Redis を使わない）
    monkeypatch.setattr(transcribe_task, "enqueue", lambda *args, **kwargs: SimpleNamespace(id="x"))

    conversation_id = _conversation(auth_client, recording_count=2)
    _upload(auth_client, conversation_id, position=1, data=M4A)
    _upload(auth_client, conversation_id, position=2, data=MP3)

    transcribe_task.transcribe_conversation(conversation_id, 1)

    body = auth_client.get(f"/conversations/{conversation_id}").json()
    assert body["transcript"] == "1 本目の話\n2 本目の話"


def test_transcription_does_nothing_until_the_recordings_are_complete(
    auth_client: TestClient,
    audio_storage: Settings,
    db_session: Session,
    job_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    no_transcription: list[int],
) -> None:
    """そろう前にジョブが動いても、途中までの原文を保存しないこと（REC-39）。"""

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(transcribe_task, "SessionLocal", session_factory)
    settings = audio_storage.model_copy(update={"redis_url": job_settings.redis_url})
    monkeypatch.setattr(transcribe_task, "get_settings", lambda: settings)
    monkeypatch.setattr(transcribe_task, "_transcribe", lambda path: "1 本目の話")

    conversation_id = _conversation(auth_client, recording_count=2)
    _upload(auth_client, conversation_id, position=1, data=M4A)

    result = transcribe_task.transcribe_conversation(conversation_id, 1)

    assert result == "録音がそろっていません"
    assert auth_client.get(f"/conversations/{conversation_id}").json()["transcript"] is None


# ================================================================ セルフレビューで足した確認


def test_a_409_does_not_overwrite_the_stored_audio(
    auth_client: TestClient, audio_storage: Settings, no_transcription: list[int]
) -> None:
    """409 のあとも、先に入っている録音の音声が変わらないこと（T-32・REC-34）。

    保存してから位置を確かめていたときは、409 を返しながら
    先に入っていた録音の音声を上書きしていた（セルフレビューで気づいた）。
    保存先のキーは位置ごとに決まる（REC-11）ので、同じ場所に別の音声が書かれる。
    """
    conversation_id = _conversation(auth_client, recording_count=2)
    first = _upload(auth_client, conversation_id, position=1, data=M4A)

    again = _upload(auth_client, conversation_id, position=1, data=MP3)

    assert again.status_code == 409, again.text
    fetched = auth_client.get(f"/conversations/{conversation_id}/recordings/{first.json()['id']}")
    assert fetched.content == M4A, "先に入っていた音声が上書きされている"
    assert fetched.headers["content-type"] == "audio/mp4"


def test_too_many_recordings_is_422(auth_client: TestClient) -> None:
    """recording_count が 21 以上は 422 になること（T-33・REC-12）。

    上限を設ける理由:
        大きな数を送られると、そろうことが無い会話ができる
        （文字起こしが永遠に始まらない）。
    """
    response = auth_client.post(
        "/conversations",
        json={"met_at": MET_AT, "recording_count": 21},
        headers=_key(),
    )

    assert response.status_code == 422, response.text


def test_a_storage_failure_leaves_the_position_free(
    auth_client: TestClient, monkeypatch: pytest.MonkeyPatch, no_transcription: list[int]
) -> None:
    """保存先に繋がらないときは、押さえた行を残さないこと（T-34・REC-34）。

    残すと「行はあるが音声が無い」録音になり、その位置が埋まったままで
    送り直せなくなる。
    """
    conversation_id = _conversation(auth_client, recording_count=1)
    unreachable = Settings(  # type: ignore[call-arg]
        _env_file=None, storage_endpoint_url="http://127.0.0.1:9"
    )
    app = auth_client.app
    assert hasattr(app, "dependency_overrides")
    app.dependency_overrides[get_storage_settings] = lambda: unreachable

    failed = _upload(auth_client, conversation_id, position=1)

    assert failed.status_code == 503, failed.text
    assert auth_client.get(f"/conversations/{conversation_id}").json()["recordings"] == []
