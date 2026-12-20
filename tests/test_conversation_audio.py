"""録音のアップロードと取得のテスト。

仕様書 docs/specs/conversation-audio.md §7 の受け入れ条件に対応する。
本物の RustFS に接続する（docker compose up -d が必要）。

録音はテスト用のバケット（karabinder-test）に置き、
前後で conversations/ 以下を消す（audio_storage）。

テストの音声について:
    実際の会話の録音はリポジトリに入れない（第三者の声を含む個人情報のため）。
    API は先頭のバイト列（マジックナンバー）で種類を判定するだけなので、
    「正しい先頭 + ダミーのバイト列」をテストの中で作って送る
    （Issue #20 の完了条件「テストにはダミー音声を使う」）。

名刺画像のテスト（tests/test_card_image.py）と同じ作りにしてある。
"""

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy.orm import Session

from app.api.deps import get_storage_settings
from app.api.routes import conversations as conversations_routes
from app.core.config import Settings
from app.core.storage import get_object
from app.models.conversation import Conversation
from tests.auth_helpers import LoggedInUser, log_in_new_user

# 先頭のバイト列だけが本物で、後ろはダミー
M4A = b"\x00\x00\x00\x20ftypM4A " + b"\x00\x00\x00\x00M4A mp42isom" + b"dummy-m4a-body"
MP3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"dummy-mp3-body"
WAV = b"RIFF" + b"\x24\x00\x00\x00" + b"WAVE" + b"dummy-wav-body"
JPEG = b"\xff\xd8\xff\xe0" + b"dummy-jpeg-body"

MET_AT = "2026-12-08T10:30:00+09:00"

# audio_storage（本物の RustFS）を、モジュール全体ではなく
# 必要なテストの引数だけに付けている理由:
#     ストレージに実際に置く・取るテストだけが RustFS を必要とする。
#     415・413・404・401 や OpenAPI の確認は、ストレージに触れる前に
#     終わるので、RustFS が無い環境でも動かせる。
#     モジュール全体に付けると、それらも道連れで動かなくなる。
#     （docker compose が使えない環境でも、動かせる分は動かしたい）


@pytest.fixture
def other(client: TestClient) -> LoggedInUser:
    return log_in_new_user(client, "other@example.com")


def _create_conversation(client: TestClient, headers: dict[str, str] | None = None) -> int:
    """名刺と会話記録を 1 件ずつ作り、会話記録の id を返す。"""
    card = client.post("/cards", json={"name": "山田太郎"}, headers=headers)
    assert card.status_code == 201, card.text
    created = client.post(
        f"/cards/{card.json()['id']}/conversations",
        json={"met_at": MET_AT},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    conversation_id: int = created.json()["id"]
    return conversation_id


def _upload(
    client: TestClient,
    conversation_id: int,
    data: bytes,
    *,
    content_type: str = "application/octet-stream",
    headers: dict[str, str] | None = None,
) -> Response:
    """録音を送る。

    content_type をわざとあいまいにしているのは、API がリクエストの
    Content-Type ではなく中身で判定していることを確かめるため（AUD-09）。
    """
    return client.post(
        f"/conversations/{conversation_id}/audio",
        files={"file": ("recording.bin", data, content_type)},
        headers=headers,
    )


def _key(conversation_id: int) -> str:
    return f"conversations/{conversation_id}/audio"


# ================================================================ アップロード


@pytest.mark.parametrize(
    ("data", "expected_type"),
    [(M4A, "audio/mp4"), (MP3, "audio/mpeg"), (WAV, "audio/wav")],
    ids=["m4a", "mp3", "wav"],
)
def test_upload_saves_audio(
    auth_client: TestClient, audio_storage: Settings, data: bytes, expected_type: str
) -> None:
    """録音が保存され、audio_url が付いた会話記録が返ること。"""
    conversation_id = _create_conversation(auth_client)

    response = _upload(auth_client, conversation_id, data)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == conversation_id
    assert body["audio_url"] == f"/conversations/{conversation_id}/audio"
    # キーそのものは返さない（ストレージの中の配置を見せない。AUD-05）
    assert "audio_key" not in body

    stored = get_object(_key(conversation_id), settings=audio_storage)
    assert stored.data == data
    assert stored.content_type == expected_type


def test_audio_url_is_null_before_upload(auth_client: TestClient) -> None:
    """アップロード前は audio_url が null であること。"""
    conversation_id = _create_conversation(auth_client)

    body = auth_client.get(f"/conversations/{conversation_id}").json()

    assert body["audio_url"] is None


def test_reupload_replaces_audio(auth_client: TestClient, audio_storage: Settings) -> None:
    """録り直しで同じキーに上書きされること（AUD-02）。

    アップロードのたびに新しいキーにすると、古い録音を消し損ねたときに
    誰にも参照されない音声（第三者の声）が残る。
    """
    conversation_id = _create_conversation(auth_client)
    _upload(auth_client, conversation_id, M4A)

    response = _upload(auth_client, conversation_id, WAV)

    assert response.status_code == 200
    stored = get_object(_key(conversation_id), settings=audio_storage)
    assert stored.data == WAV
    assert stored.content_type == "audio/wav"


def test_upload_rejects_other_formats(auth_client: TestClient) -> None:
    """音声以外のファイルは 415 で拒否すること（Issue #20 の完了条件）。"""
    conversation_id = _create_conversation(auth_client)

    response = _upload(auth_client, conversation_id, JPEG)

    assert response.status_code == 415
    assert response.json() == {"detail": "m4a・mp3・WAV の音声だけを受け付けます"}


def test_upload_rejects_empty_file(auth_client: TestClient) -> None:
    """空のファイルは 422 で拒否すること。"""
    conversation_id = _create_conversation(auth_client)

    response = _upload(auth_client, conversation_id, b"")

    assert response.status_code == 422
    assert response.json() == {"detail": "録音が空です"}


def test_upload_rejects_too_large_file(
    auth_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """上限を超えるファイルは 413 で拒否すること（Issue #20 の完了条件）。

    上限を小さくして試す理由:
        本物の 50 MB を送るテストにすると、1 回の実行で 50 MB 以上の
        バイト列を作って流すことになり、テストが重くなる。
        確かめたいのは「上限を 1 バイト超えたら 413」という境界の判定で、
        上限の値そのものは別のテスト（test_conversation_audio_types.py の
        test_max_audio_bytes_is_50mb）で固定している。

        route が import した名前を差し替えるので、
        app.core.conversation_audio ではなく
        app.api.routes.conversations の方を patch する
        （from ... import で取り込んだ値は、取り込んだ側に束縛される）。
    """
    conversation_id = _create_conversation(auth_client)
    monkeypatch.setattr(conversations_routes, "MAX_AUDIO_BYTES", len(M4A))

    response = _upload(auth_client, conversation_id, M4A + b"\x00")

    assert response.status_code == 413
    assert response.json() == {"detail": "録音が大きすぎます（上限 50 MB）"}


def test_upload_of_exactly_the_limit_is_accepted(
    auth_client: TestClient, audio_storage: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """上限ちょうどは受け付けること（境界値）。"""
    conversation_id = _create_conversation(auth_client)
    monkeypatch.setattr(conversations_routes, "MAX_AUDIO_BYTES", len(M4A))

    response = _upload(auth_client, conversation_id, M4A)

    assert response.status_code == 200
    assert get_object(_key(conversation_id), settings=audio_storage).data == M4A


def test_upload_writes_nothing_when_rejected(
    auth_client: TestClient, audio_storage: Settings, db_session: Session
) -> None:
    """拒否されたときは、ストレージにも DB にも何も書かないこと（AUD-10）。"""
    conversation_id = _create_conversation(auth_client)

    assert _upload(auth_client, conversation_id, JPEG).status_code == 415

    db_session.expire_all()
    conversation = db_session.get(Conversation, conversation_id)
    assert conversation is not None
    assert conversation.audio_key is None

    listed = auth_client.get(f"/conversations/{conversation_id}/audio")
    assert listed.status_code == 404


# ================================================================ 取得


def test_get_audio_returns_bytes_and_headers(
    auth_client: TestClient, audio_storage: Settings
) -> None:
    """録音のバイト列と、キャッシュを抑えるヘッダーが返ること（AUD-12）。"""
    conversation_id = _create_conversation(auth_client)
    _upload(auth_client, conversation_id, M4A)

    response = auth_client.get(f"/conversations/{conversation_id}/audio")

    assert response.status_code == 200
    assert response.content == M4A
    assert response.headers["content-type"] == "audio/mp4"
    assert response.headers["cache-control"] == "private, no-cache"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_get_audio_without_upload_is_404(auth_client: TestClient) -> None:
    """録音が無い会話記録では 404 になること。"""
    conversation_id = _create_conversation(auth_client)

    response = auth_client.get(f"/conversations/{conversation_id}/audio")

    assert response.status_code == 404
    assert response.json() == {"detail": "録音がありません"}


def test_get_audio_missing_in_storage_is_404(
    auth_client: TestClient, db_session: Session, audio_storage: Settings
) -> None:
    """audio_key があるのにストレージに無い場合も、録音が無いのと同じ 404。

    利用者から見れば「録音が取れない」という同じ状況なので、
    500 ではなく 404 にする（名刺画像の IMG-13 と同じ）。

    audio_storage（本物の RustFS）が必要な理由:
        「つながるが、そのキーが無い」状態を作る必要がある。
        ストレージが落ちている環境では接続の失敗（503）になり、
        確かめたい経路を通らない。
    """
    conversation_id = _create_conversation(auth_client)
    conversation = db_session.get(Conversation, conversation_id)
    assert conversation is not None
    conversation.audio_key = _key(conversation_id)
    db_session.flush()

    response = auth_client.get(f"/conversations/{conversation_id}/audio")

    assert response.status_code == 404
    assert response.json() == {"detail": "録音がありません"}


# ================================================================ ログインと持ち主


@pytest.mark.parametrize("method", ["POST", "GET"])
def test_requires_login(client: TestClient, method: str) -> None:
    """未ログインでは 401 になること。"""
    response = client.request(method, "/conversations/1/audio")

    assert response.status_code == 401


@pytest.mark.parametrize("method", ["POST", "GET"])
def test_missing_conversation_is_404(auth_client: TestClient, method: str) -> None:
    """存在しない会話記録では 404 になること。"""
    response = auth_client.request(method, "/conversations/999999/audio")

    assert response.status_code == 404
    assert response.json() == {"detail": "会話記録が見つかりません (id=999999)"}


def test_cannot_upload_to_another_users_conversation(
    auth_client: TestClient, other: LoggedInUser
) -> None:
    """他のユーザーの会話記録にはアップロードできないこと（Issue #20 の完了条件）。

    403 ではなく 404 にするのは、「その id の会話記録は存在する」ことを
    知らせないため（CONV-13）。
    """
    conversation_id = _create_conversation(auth_client)

    response = _upload(auth_client, conversation_id, M4A, headers=other.headers)

    assert response.status_code == 404


def test_cannot_get_another_users_audio(
    auth_client: TestClient, other: LoggedInUser, audio_storage: Settings
) -> None:
    """他のユーザーの録音は取得できないこと。"""
    conversation_id = _create_conversation(auth_client)
    _upload(auth_client, conversation_id, M4A)

    response = auth_client.get(f"/conversations/{conversation_id}/audio", headers=other.headers)

    assert response.status_code == 404


# ================================================================ ストレージの障害


def test_upload_returns_503_when_storage_is_unreachable(auth_client: TestClient) -> None:
    """ストレージに接続できないときは 503 を返すこと。

    つながらない接続先に差し替えて確かめる。
    500（サーバーの不具合）ではなく 503（一時的に使えない）にするのは、
    利用者が「あとで試す」と判断できるようにするため。
    """
    conversation_id = _create_conversation(auth_client)
    broken = get_storage_settings().model_copy(
        update={"storage_endpoint_url": "http://127.0.0.1:9"}
    )
    auth_client.app.dependency_overrides[get_storage_settings] = lambda: broken  # type: ignore[attr-defined]
    try:
        response = _upload(auth_client, conversation_id, M4A)
    finally:
        auth_client.app.dependency_overrides.pop(get_storage_settings)  # type: ignore[attr-defined]

    assert response.status_code == 503
    assert response.json() == {"detail": "録音の保存先に接続できません"}


# ================================================================ OpenAPI


def test_openapi_contains_audio_endpoints(auth_client: TestClient) -> None:
    """OpenAPI 仕様に 2 本が載り、audio_key が出ていないこと。"""
    schema = auth_client.get("/openapi.json").json()

    upload = schema["paths"]["/conversations/{conversation_id}/audio"]["post"]
    # 409 は #69 で足した（複数の録音を使う会話への単一録音の登録。REC-36）
    assert sorted(upload["responses"]) == ["200", "404", "409", "413", "415", "422", "503"]

    download = schema["paths"]["/conversations/{conversation_id}/audio"]["get"]
    assert "audio/mp4" in download["responses"]["200"]["content"]

    # 入力に録音の項目が無いこと（アップロードの API だけが書き込む。AUD-04）
    for name in ("ConversationCreate", "ConversationUpdate"):
        properties = schema["components"]["schemas"][name]["properties"]
        assert "audio_url" not in properties
        assert "audio_key" not in properties

    # 出力は audio_url（相対パス）だけで、キーは出さない
    for name in ("ConversationRead", "ConversationSummaryRead"):
        properties = schema["components"]["schemas"][name]["properties"]
        assert "audio_url" in properties
        assert "audio_key" not in properties
