"""会話・録音の共有範囲と、チーム用の読み取り API（Issue #74）のテスト。

仕様書 docs/specs/team-sharing.md §4・§5・§6 に対応する。
録音を実際に置く・取るテストだけが本物の RustFS を使う（audio_storage）。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import Engine

from app.api.routes import conversations as conversations_routes
from app.core.config import Settings
from tests.auth_helpers import LoggedInUser, log_in_new_user

MET_AT = "2026-12-15T10:30:00+09:00"
M4A = b"\x00\x00\x00\x20ftypM4A " + b"\x00\x00\x00\x00M4A mp42isom" + b"dummy-m4a-body"
PRIVATE = {"share_scope": "private", "recording_share_scope": "private"}
CONVERSATION_ONLY = {"share_scope": "team", "recording_share_scope": "private"}
WITH_RECORDING = {"share_scope": "team", "recording_share_scope": "team"}


@pytest.fixture
def owner(client: TestClient) -> LoggedInUser:
    return log_in_new_user(client, "owner@example.com")


@pytest.fixture
def teammate(client: TestClient) -> LoggedInUser:
    return log_in_new_user(client, "teammate@example.com")


@pytest.fixture
def outsider(client: TestClient) -> LoggedInUser:
    return log_in_new_user(client, "outsider@example.com")


@pytest.fixture
def team(client: TestClient, owner: LoggedInUser, teammate: LoggedInUser) -> None:
    """owner が管理者、teammate がメンバーのチーム。"""
    created = client.post("/teams", json={"name": "営業部"}, headers=owner.headers)
    assert created.status_code == 201, created.text
    added = client.post(
        "/teams/me/members", json={"email": "teammate@example.com"}, headers=owner.headers
    )
    assert added.status_code == 201, added.text


@pytest.fixture
def no_transcription(monkeypatch: pytest.MonkeyPatch) -> None:
    """録音を送ったときの文字起こしのジョブを積まない。

    tests/test_conversation_recordings.py と同じ。
    """
    monkeypatch.setattr(
        conversations_routes, "enqueue", lambda *args, **kwargs: SimpleNamespace(id="job-1")
    )


def _conversation(
    client: TestClient,
    user: LoggedInUser,
    *,
    met_at: str = MET_AT,
    card: dict[str, Any] | None = None,
    **fields: Any,
) -> int:
    created_card = client.post("/cards", json=card or {"name": "山田太郎"}, headers=user.headers)
    assert created_card.status_code == 201, created_card.text
    created = client.post(
        f"/cards/{created_card.json()['id']}/conversations",
        json={"met_at": met_at, **fields},
        headers=user.headers,
    )
    assert created.status_code == 201, created.text
    conversation_id: int = created.json()["id"]
    return conversation_id


def _set_text(client: TestClient, user: LoggedInUser, conversation_id: int, **fields: str) -> None:
    """文字起こし・要約を書き込む（PATCH）。"""
    response = client.patch(
        f"/conversations/{conversation_id}",
        json={"summary": "要約", **fields},
        headers=user.headers,
    )
    assert response.status_code == 200, response.text


def _put_sharing(
    client: TestClient, user: LoggedInUser, conversation_id: int, body: dict[str, Any]
) -> Any:
    return client.put(f"/conversations/{conversation_id}/sharing", json=body, headers=user.headers)


def _share(
    client: TestClient, user: LoggedInUser, conversation_id: int, body: dict[str, str]
) -> None:
    response = _put_sharing(client, user, conversation_id, body)
    assert response.status_code == 200, response.text


def _team_list(client: TestClient, user: LoggedInUser, **params: int) -> list[dict[str, Any]]:
    response = client.get("/team/conversations", params=params, headers=user.headers)
    assert response.status_code == 200, response.text
    body: list[dict[str, Any]] = response.json()
    return body


# ================================================================ 共有範囲の設定


def test_get_and_put_sharing(client: TestClient, owner: LoggedInUser, team: None) -> None:
    """既定は両方 private。変更すると 200 で今の値が返る（TEAM-03、TEAM-16、T-10）。"""
    conversation_id = _conversation(client, owner)
    url = f"/conversations/{conversation_id}/sharing"

    assert client.get(url, headers=owner.headers).json() == PRIVATE
    updated = _put_sharing(client, owner, conversation_id, CONVERSATION_ONLY)

    assert (updated.status_code, updated.json()) == (200, CONVERSATION_ONLY)
    assert client.get(url, headers=owner.headers).json() == CONVERSATION_ONLY


def test_recording_cannot_be_shared_alone(
    client: TestClient, owner: LoggedInUser, team: None
) -> None:
    """会話を共有せずに録音だけを共有すると 422。値・項目の誤りも 422（TEAM-04、TEAM-14、T-11）。"""
    conversation_id = _conversation(client, owner)

    bad_bodies: list[dict[str, Any]] = [
        {"share_scope": "private", "recording_share_scope": "team"},
        {"share_scope": "everyone", "recording_share_scope": "private"},
        {"share_scope": "team"},
        {**PRIVATE, "owner_id": 1},
    ]
    for body in bad_bodies:
        assert _put_sharing(client, owner, conversation_id, body).status_code == 422, body


def test_sharing_to_team_requires_a_team(client: TestClient, outsider: LoggedInUser) -> None:
    """チームに入っていないのに team にすると 409。private には戻せる（TEAM-15、T-12）。"""
    conversation_id = _conversation(client, outsider)

    shared = _put_sharing(client, outsider, conversation_id, CONVERSATION_ONLY)
    kept_private = _put_sharing(client, outsider, conversation_id, PRIVATE)

    assert (shared.status_code, shared.json()) == (409, {"detail": "チームに入っていません"})
    assert kept_private.status_code == 200


def test_other_users_sharing_is_404(
    client: TestClient, owner: LoggedInUser, teammate: LoggedInUser, team: None
) -> None:
    """他のユーザーの会話の共有範囲は、同じチームでも取得・変更とも 404（TEAM-13、T-13）。"""
    conversation_id = _conversation(client, owner)
    url = f"/conversations/{conversation_id}/sharing"

    assert client.get(url, headers=teammate.headers).status_code == 404
    assert _put_sharing(client, teammate, conversation_id, WITH_RECORDING).status_code == 404
    assert client.get(url, headers=owner.headers).json() == PRIVATE


# ================================================================ チーム用の読み取り


def test_team_list_shows_only_shared_conversations_of_my_team(
    client: TestClient,
    owner: LoggedInUser,
    teammate: LoggedInUser,
    outsider: LoggedInUser,
    team: None,
) -> None:
    """共有された会話だけが、同じチームの人に見える（TEAM-17、TEAM-18、T-14）。"""
    shared_old = _conversation(client, owner, met_at="2026-12-01T10:00:00+09:00")
    shared_new = _conversation(client, teammate, met_at="2026-12-10T10:00:00+09:00")
    not_shared = _conversation(client, owner)
    _share(client, owner, shared_old, CONVERSATION_ONLY)
    _share(client, teammate, shared_new, WITH_RECORDING)
    del not_shared

    # 別のチームの人が共有した会話は見えない
    client.post("/teams", json={"name": "別のチーム"}, headers=outsider.headers)
    _share(client, outsider, _conversation(client, outsider), WITH_RECORDING)

    for viewer in (owner, teammate):
        listed = _team_list(client, viewer)
        assert [item["id"] for item in listed] == [shared_new, shared_old], "新しい順・自分の分も"
    assert listed[0]["owner"] == {"user_id": teammate.id, "email": "teammate@example.com"}
    assert listed[1]["recording_shared"] is False
    assert listed[0]["recording_shared"] is True
    assert [item["owner"]["user_id"] for item in _team_list(client, outsider)] == [outsider.id]


def test_team_list_requires_a_team(client: TestClient, outsider: LoggedInUser) -> None:
    """チームに入っていなければ一覧は 404（TEAM-06、TEAM-18）。"""
    response = client.get("/team/conversations", headers=outsider.headers)

    assert (response.status_code, response.json()) == (404, {"detail": "チームに入っていません"})


def test_unshared_conversation_is_404(
    client: TestClient, owner: LoggedInUser, teammate: LoggedInUser, team: None
) -> None:
    """共有されていない会話・無い会話は、同じ 404（TEAM-19、T-15）。"""
    conversation_id = _conversation(client, owner)

    unshared = client.get(f"/team/conversations/{conversation_id}", headers=teammate.headers)
    missing = client.get("/team/conversations/999999", headers=teammate.headers)

    assert unshared.status_code == 404
    assert unshared.json() == {"detail": f"会話記録が見つかりません (id={conversation_id})"}
    assert missing.status_code == 404


def test_conversation_only_hides_recordings_and_transcript(
    client: TestClient,
    owner: LoggedInUser,
    teammate: LoggedInUser,
    team: None,
    audio_storage: Settings,
    no_transcription: None,
) -> None:
    """会話だけを共有すると、録音・文字起こしは返らず、どの URL でも録音を取れない（T-16）。

    Issue #74 の完了条件「音声の URL を直接指定しても録音を取得できない」。
    """
    conversation_id = _conversation(client, owner)
    uploaded = client.post(
        f"/conversations/{conversation_id}/audio",
        files={"file": ("recording.bin", M4A, "application/octet-stream")},
        headers=owner.headers,
    )
    assert uploaded.status_code == 200, uploaded.text
    # 録音を送ると文字起こしと要約は空に戻る（作り直すため）ので、そのあとで入れる
    _set_text(client, owner, conversation_id, transcript="社外秘の話をそのまま書いた文字起こし")
    _share(client, owner, conversation_id, CONVERSATION_ONLY)

    detail = client.get(f"/team/conversations/{conversation_id}", headers=teammate.headers)
    team_url = f"/team/conversations/{conversation_id}/audio"
    team_audio = client.get(team_url, headers=teammate.headers)
    owner_audio = client.get(f"/conversations/{conversation_id}/audio", headers=teammate.headers)

    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["summary"] == "要約"
    assert body["transcript"] is None
    assert body["audio_url"] is None
    assert body["recordings"] == []
    assert "社外秘" not in detail.text
    assert (team_audio.status_code, team_audio.json()) == (404, {"detail": "録音がありません"})
    assert owner_audio.status_code == 404


def test_shared_recording_can_be_fetched(
    client: TestClient,
    owner: LoggedInUser,
    teammate: LoggedInUser,
    team: None,
    audio_storage: Settings,
    no_transcription: None,
) -> None:
    """録音も共有すると、文字起こしが返り、チーム用の URL で録音を取れる（T-17）。

    単一の録音（旧方式）と、複数の録音（新方式）の両方を確かめる。
    """
    single = _conversation(client, owner)
    client.post(
        f"/conversations/{single}/audio",
        files={"file": ("recording.bin", M4A, "application/octet-stream")},
        headers=owner.headers,
    )
    _set_text(client, owner, single, transcript="文字起こし")
    multi = client.post(
        "/conversations",
        json={"met_at": MET_AT, "recording_count": 1},
        headers={**owner.headers, "Idempotency-Key": str(uuid4())},
    ).json()["id"]
    recorded = client.post(
        f"/conversations/{multi}/recordings",
        files={"file": ("recording.bin", M4A, "application/octet-stream")},
        data={"position": "1"},
        headers={**owner.headers, "Idempotency-Key": str(uuid4())},
    )
    assert recorded.status_code == 201, recorded.text
    for conversation_id in (single, multi):
        _share(client, owner, conversation_id, WITH_RECORDING)

    single_body = client.get(f"/team/conversations/{single}", headers=teammate.headers).json()
    assert single_body["transcript"] == "文字起こし"
    assert single_body["audio_url"] == f"/team/conversations/{single}/audio"
    audio = client.get(single_body["audio_url"], headers=teammate.headers)
    assert audio.status_code == 200
    assert audio.content == M4A
    assert audio.headers["cache-control"] == "private, no-cache"
    assert audio.headers["x-content-type-options"] == "nosniff"

    multi_body = client.get(f"/team/conversations/{multi}", headers=teammate.headers).json()
    [recording] = multi_body["recordings"]
    assert recording["audio_url"] == (f"/team/conversations/{multi}/recordings/{recording['id']}")
    fetched = client.get(recording["audio_url"], headers=teammate.headers)
    assert (fetched.status_code, fetched.content) == (200, M4A)

    # 共有をやめると、その時から取れない
    _share(client, owner, multi, CONVERSATION_ONLY)
    assert client.get(recording["audio_url"], headers=teammate.headers).status_code == 404


def test_participants_show_only_business_card_basics(
    client: TestClient, owner: LoggedInUser, teammate: LoggedInUser, team: None
) -> None:
    """参加者は氏名・会社名・部署・役職だけ。電話番号やメールアドレスは返らない（TEAM-24、T-18）。"""
    card = {
        "name": "山田太郎",
        "company": "株式会社サンプル",
        "department": "情報システム部",
        "job_title": "部長",
        "phone": "03-0000-0000",
        "email": "yamada@example.com",
    }
    conversation_id = _conversation(client, owner, card=card, note="会話のメモ")
    _share(client, owner, conversation_id, CONVERSATION_ONLY)

    response = client.get(f"/team/conversations/{conversation_id}", headers=teammate.headers)

    assert response.json()["participants"] == [
        {
            "name": "山田太郎",
            "company": "株式会社サンプル",
            "department": "情報システム部",
            "job_title": "部長",
        }
    ]
    assert response.json()["note"] == "会話のメモ"
    assert "03-0000-0000" not in response.text
    assert "yamada@example.com" not in response.text


def test_removed_member_loses_access_immediately(
    client: TestClient, owner: LoggedInUser, teammate: LoggedInUser, team: None
) -> None:
    """外されたメンバーは、その時から共有された会話を読めない（TEAM-17、T-19）。"""
    conversation_id = _conversation(client, owner)
    _share(client, owner, conversation_id, CONVERSATION_ONLY)
    url = f"/team/conversations/{conversation_id}"
    assert client.get(url, headers=teammate.headers).status_code == 200

    client.delete(f"/teams/me/members/{teammate.id}", headers=owner.headers)

    assert client.get(url, headers=teammate.headers).status_code == 404
    assert client.get("/team/conversations", headers=teammate.headers).status_code == 404


@contextmanager
def _count_selects() -> Iterator[list[str]]:
    statements: list[str] = []

    def before_cursor_execute(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(Engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(Engine, "before_cursor_execute", before_cursor_execute)


def _list_selects(client: TestClient, owner: LoggedInUser, viewer: LoggedInUser, count: int) -> int:
    for index in range(count):
        conversation_id = _conversation(client, owner, card={"name": f"相手 {index}"})
        client.post(
            f"/conversations/{conversation_id}/tags",
            json={"name": f"タグ {index}"},
            headers=owner.headers,
        )
        _share(client, owner, conversation_id, CONVERSATION_ONLY)
    with _count_selects() as statements:
        assert len(_team_list(client, viewer)) == count
    return len(statements)


def test_team_list_select_count_is_constant(client: TestClient) -> None:
    """一覧の SELECT の本数は、会話が 1 件でも 5 件でも同じ（TEAM-25、T-20）。"""
    counts = []
    for size, prefix in ((1, "one"), (5, "five")):
        admin = log_in_new_user(client, f"{prefix}-admin@example.com")
        viewer = log_in_new_user(client, f"{prefix}-viewer@example.com")
        client.post("/teams", json={"name": prefix}, headers=admin.headers)
        client.post(
            "/teams/me/members",
            json={"email": f"{prefix}-viewer@example.com"},
            headers=admin.headers,
        )
        counts.append(_list_selects(client, admin, viewer, size))

    assert counts[0] == counts[1]


def test_team_list_pagination(
    client: TestClient, owner: LoggedInUser, teammate: LoggedInUser, team: None
) -> None:
    """limit・offset で区切れる。範囲外は 422（TEAM-18）。"""
    ids = []
    for day in range(10, 14):
        conversation_id = _conversation(client, owner, met_at=f"2026-12-{day}T10:00:00+09:00")
        _share(client, owner, conversation_id, CONVERSATION_ONLY)
        ids.append(conversation_id)

    assert [item["id"] for item in _team_list(client, teammate, limit=2)] == ids[::-1][:2]
    assert [item["id"] for item in _team_list(client, teammate, limit=2, offset=2)] == ids[::-1][2:]
    bad = client.get("/team/conversations", params={"limit": 0}, headers=teammate.headers)
    assert bad.status_code == 422
