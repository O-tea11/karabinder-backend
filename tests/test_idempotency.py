"""再送による二重登録の防止（Issue #68）のテスト。

仕様書 docs/specs/idempotency.md §5 の受け入れ条件に対応する。

キーは端末が発行する UUID なので、テストでも uuid4() で作る。
「同じキーで送り直す」ことが要点なので、テストの中で使い回す。
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.api.deps import get_storage_settings
from app.api.routes import conversations as conversations_routes
from app.core.config import Settings
from app.crud.idempotency import purge_expired
from app.models.card import Card
from app.models.conversation import Conversation
from app.models.idempotency_key import IdempotencyKey
from app.models.note import Note
from tests.auth_helpers import LoggedInUser, log_in_new_user

MET_AT = "2026-12-15T10:30:00+09:00"
# 中身で種類を判定するので、先頭だけ本物に合わせたダミーで足りる
# （tests/test_conversation_audio.py と同じ値）
M4A = b"\x00\x00\x00\x20ftypM4A " + b"\x00\x00\x00\x00M4A mp42isom" + b"dummy-m4a-body"
JPEG = b"\xff\xd8\xff\xe0" + b"dummy-jpeg-body"


def _key() -> dict[str, str]:
    """新しいキーを持つヘッダーを作る。"""
    return {"Idempotency-Key": str(uuid4())}


def _card_count(db_session: Session, *, name: str) -> int:
    count = db_session.scalar(select(func.count()).select_from(Card).where(Card.name == name))
    assert count is not None
    return count


# ================================================================ 基本


def test_same_key_creates_only_one_card(auth_client: TestClient, db_session: Session) -> None:
    """同じキーで 2 回送っても、名刺は 1 枚で同じ ID が返ること（T-01）。"""
    headers = _key()

    first = auth_client.post("/cards", json={"name": "山田太郎"}, headers=headers)
    second = auth_client.post("/cards", json={"name": "山田太郎"}, headers=headers)

    assert first.status_code == 201, first.text
    # 再送でも初回と同じ成功コードを返す（IDEM-16）
    assert second.status_code == 201, second.text
    assert second.json()["id"] == first.json()["id"]
    assert _card_count(db_session, name="山田太郎") == 1


def test_different_keys_create_different_cards(
    auth_client: TestClient, db_session: Session
) -> None:
    """キーが違えば、同じ内容でも別の名刺になること（T-02）。"""
    first = auth_client.post("/cards", json={"name": "山田太郎"}, headers=_key())
    second = auth_client.post("/cards", json={"name": "山田太郎"}, headers=_key())

    assert first.json()["id"] != second.json()["id"]
    assert _card_count(db_session, name="山田太郎") == 2


def test_without_a_key_every_request_creates_a_card(
    auth_client: TestClient, db_session: Session
) -> None:
    """キーが無ければ、これまでどおり毎回作られること（T-03・IDEM-02）。"""
    auth_client.post("/cards", json={"name": "山田太郎"})
    auth_client.post("/cards", json={"name": "山田太郎"})

    assert _card_count(db_session, name="山田太郎") == 2


def test_a_key_that_is_not_a_uuid_is_422(auth_client: TestClient, db_session: Session) -> None:
    """UUID でないキーは 422 で、名刺も作られないこと（T-04・IDEM-10）。"""
    response = auth_client.post(
        "/cards", json={"name": "山田太郎"}, headers={"Idempotency-Key": "device-1"}
    )

    assert response.status_code == 422, response.text
    assert _card_count(db_session, name="山田太郎") == 0


# ================================================================ 入力の照合


def test_same_key_with_a_different_body_is_409(
    auth_client: TestClient, db_session: Session
) -> None:
    """同じキーで本文を変えると 409 key_mismatch になること（T-05・IDEM-13）。"""
    headers = _key()
    auth_client.post("/cards", json={"name": "山田太郎"}, headers=headers)

    response = auth_client.post("/cards", json={"name": "佐藤花子"}, headers=headers)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "key_mismatch"
    assert _card_count(db_session, name="佐藤花子") == 0


def test_same_key_with_a_different_path_is_409(auth_client: TestClient) -> None:
    """同じキーで対象（パス）を変えると 409 key_mismatch になること（T-06）。"""
    first_card = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    second_card = auth_client.post("/cards", json={"name": "佐藤花子"}).json()["id"]
    headers = _key()
    body = {"body": "紹介してもらった"}
    assert (
        auth_client.post(f"/cards/{first_card}/notes", json=body, headers=headers).status_code
        == 201
    )

    response = auth_client.post(f"/cards/{second_card}/notes", json=body, headers=headers)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "key_mismatch"
    assert auth_client.get(f"/cards/{second_card}").json()["notes"] == []


def test_the_order_of_json_fields_does_not_matter(
    auth_client: TestClient, db_session: Session
) -> None:
    """JSON の項目の順序が違っても、同じ入力として扱われること（T-07・IDEM-12）。

    端末が送り直すたびに同じ並びの JSON を作る保証は無い。
    並びで別の操作と判定されると、二重に登録されてしまう。
    """
    headers = _key()
    first = auth_client.post(
        "/cards", json={"name": "山田太郎", "company": "株式会社サンプル"}, headers=headers
    )

    second = auth_client.post(
        "/cards", json={"company": "株式会社サンプル", "name": "山田太郎"}, headers=headers
    )

    assert second.status_code == 201, second.text
    assert second.json()["id"] == first.json()["id"]
    assert _card_count(db_session, name="山田太郎") == 1


def test_a_request_in_progress_is_409_with_retry_after(
    auth_client: TestClient, db_session: Session
) -> None:
    """処理中の行があると 409 in_progress と Retry-After を返すこと（T-08・IDEM-14）。

    処理中の状態の作り方:
        本物の 2 台を同時に動かす代わりに、完了の記録（completed_at）を
        消して「確保したまま終わっていない」状態に戻す。
    """
    headers = _key()
    created = auth_client.post("/cards", json={"name": "山田太郎"}, headers=headers)
    assert created.status_code == 201, created.text
    db_session.execute(
        update(IdempotencyKey)
        .where(IdempotencyKey.key == headers["Idempotency-Key"])
        .values(completed_at=None, resource_id=None, resource_kind=None, response_status=None)
    )
    db_session.commit()

    response = auth_client.post("/cards", json={"name": "山田太郎"}, headers=headers)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "in_progress"
    assert response.headers["Retry-After"] == "1"
    assert _card_count(db_session, name="山田太郎") == 1


def test_another_user_with_the_same_uuid_gets_their_own_card(
    auth_client: TestClient, client: TestClient, db_session: Session
) -> None:
    """別のユーザーが同じ UUID を使っても、元の ID は返らないこと（T-09・IDEM-06）。"""
    headers = _key()
    mine = auth_client.post("/cards", json={"name": "山田太郎"}, headers=headers)
    other: LoggedInUser = log_in_new_user(client, "other-idempotency@example.com")

    theirs = auth_client.post(
        "/cards", json={"name": "山田太郎"}, headers={**headers, **other.headers}
    )

    assert theirs.status_code == 201, theirs.text
    assert theirs.json()["id"] != mine.json()["id"]
    assert _card_count(db_session, name="山田太郎") == 2


# ================================================================ 他のエンドポイント


def test_conversations_and_notes_do_not_duplicate(
    auth_client: TestClient, db_session: Session
) -> None:
    """会話記録とメモでも、同じキーで重複しないこと（T-10）。"""
    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    conversation_headers = _key()
    note_headers = _key()

    first_conversation = auth_client.post(
        f"/cards/{card_id}/conversations", json={"met_at": MET_AT}, headers=conversation_headers
    )
    second_conversation = auth_client.post(
        f"/cards/{card_id}/conversations", json={"met_at": MET_AT}, headers=conversation_headers
    )
    first_note = auth_client.post(
        f"/cards/{card_id}/notes", json={"body": "紹介してもらった"}, headers=note_headers
    )
    second_note = auth_client.post(
        f"/cards/{card_id}/notes", json={"body": "紹介してもらった"}, headers=note_headers
    )

    assert second_conversation.status_code == 201, second_conversation.text
    assert second_conversation.json()["id"] == first_conversation.json()["id"]
    assert second_note.json()["id"] == first_note.json()["id"]
    assert db_session.scalar(select(func.count()).select_from(Conversation)) == 1
    assert db_session.scalar(select(func.count()).select_from(Note)) == 1


def test_resending_an_audio_upload_does_not_store_it_twice(
    auth_client: TestClient,
    audio_storage: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """録音を同じキーで 2 回送っても、保存もジョブも 1 回だけであること（T-11）。

    multipart は境界の文字列が毎回変わるので、バイト列をそのまま照合すると
    「別の入力」と判定されてしまう（IDEM-12）。
    """
    enqueued: list[int] = []

    def fake_enqueue(func: object, *args: object, **kwargs: object) -> object:
        """積まれた回数を数える。route が import した名前を差し替える。"""
        enqueued.append(1)
        return SimpleNamespace(id="job-1")

    monkeypatch.setattr(conversations_routes, "enqueue", fake_enqueue)

    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    conversation_id = auth_client.post(
        f"/cards/{card_id}/conversations", json={"met_at": MET_AT}
    ).json()["id"]
    headers = _key()

    first = auth_client.post(
        f"/conversations/{conversation_id}/audio",
        files={"file": ("memo.m4a", M4A, "audio/mp4")},
        headers=headers,
    )
    # 送り直しでは、境界の文字列が変わる（multipart）。中身で照合するので同じ操作になる
    second = auth_client.post(
        f"/conversations/{conversation_id}/audio",
        files={"file": ("memo.m4a", M4A, "audio/mp4")},
        headers=headers,
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert second.json()["id"] == first.json()["id"]
    # ジョブは 1 回だけ積まれる（IDEM-15）
    assert len(enqueued) == 1


# ================================================================ 削除・失敗・保持期間


def test_resending_after_deletion_is_404(auth_client: TestClient, db_session: Session) -> None:
    """作られたものを削除したあとの再送は 404 で、作り直さないこと（T-12・IDEM-17）。"""
    headers = _key()
    created = auth_client.post("/cards", json={"name": "山田太郎"}, headers=headers)
    assert auth_client.delete(f"/cards/{created.json()['id']}").status_code == 204

    response = auth_client.post("/cards", json={"name": "山田太郎"}, headers=headers)

    assert response.status_code == 404, response.text
    assert _card_count(db_session, name="山田太郎") == 0


def test_a_failed_request_can_be_retried_with_the_same_key(
    auth_client: TestClient, db_session: Session
) -> None:
    """処理が失敗したあとは、同じキーで再試行できること（T-13・IDEM-18）。

    失敗の作り方:
        存在しない名刺へのメモの登録（404）。キーを確保したあとに
        route が例外で終わる経路を通る。行が残ってしまうと、
        名刺を作り直しても同じキーでは二度と登録できなくなる。
    """
    headers = _key()
    failed = auth_client.post(
        "/cards/999999/notes", json={"body": "紹介してもらった"}, headers=headers
    )
    assert failed.status_code == 404, failed.text
    assert db_session.scalar(select(func.count()).select_from(IdempotencyKey)) == 0

    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    retried = auth_client.post(
        f"/cards/{card_id}/notes", json={"body": "紹介してもらった"}, headers=headers
    )

    assert retried.status_code == 201, retried.text


def test_an_expired_key_is_treated_as_new(auth_client: TestClient, db_session: Session) -> None:
    """保持期間を過ぎた行は無いものとして扱われること（T-14・IDEM-21）。"""
    headers = _key()
    first = auth_client.post("/cards", json={"name": "山田太郎"}, headers=headers)
    db_session.execute(
        update(IdempotencyKey)
        .where(IdempotencyKey.key == headers["Idempotency-Key"])
        .values(created_at=datetime.now(UTC) - timedelta(days=31))
    )
    db_session.commit()

    second = auth_client.post("/cards", json={"name": "山田太郎"}, headers=headers)

    assert second.status_code == 201, second.text
    assert second.json()["id"] != first.json()["id"]
    assert _card_count(db_session, name="山田太郎") == 2


def test_purge_removes_only_expired_rows(auth_client: TestClient, db_session: Session) -> None:
    """後片付けが、30 日より古い行だけを消すこと（T-15・IDEM-22）。"""
    old = _key()
    fresh = _key()
    auth_client.post("/cards", json={"name": "山田太郎"}, headers=old)
    auth_client.post("/cards", json={"name": "佐藤花子"}, headers=fresh)
    db_session.execute(
        update(IdempotencyKey)
        .where(IdempotencyKey.key == old["Idempotency-Key"])
        .values(created_at=datetime.now(UTC) - timedelta(days=31))
    )
    db_session.commit()

    deleted = purge_expired(db_session)

    assert deleted == 1
    remaining = db_session.scalars(select(IdempotencyKey.key)).all()
    assert list(remaining) == [fresh["Idempotency-Key"]]


def test_a_503_releases_the_key(auth_client: TestClient, db_session: Session) -> None:
    """保存先に繋がらず 503 で終わったら、キーを手放すこと（IDEM-18）。

    T-13（存在しない名刺へのメモ）との違い:
        あちらは依存関係（OwnedCard）が 404 を投げるので、キーを確保する前に
        終わることもある。ここは画像の保存まで進んでから失敗する経路なので、
        「確保したキーを route の例外で手放す」ところを確かめられる。
    """
    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    unreachable = Settings(  # type: ignore[call-arg]
        _env_file=None, storage_endpoint_url="http://127.0.0.1:9"
    )
    app = auth_client.app
    assert hasattr(app, "dependency_overrides")
    app.dependency_overrides[get_storage_settings] = lambda: unreachable
    headers = _key()

    response = auth_client.post(
        f"/cards/{card_id}/image",
        files={"file": ("card.jpg", JPEG, "image/jpeg")},
        headers=headers,
    )

    assert response.status_code == 503, response.text
    assert db_session.scalar(select(func.count()).select_from(IdempotencyKey)) == 0


# ================================================================ セルフレビューで足した確認


def test_other_spellings_of_the_same_uuid_are_the_same_key(
    auth_client: TestClient, db_session: Session
) -> None:
    """UUID の別の書き方も受け付け、同じキーとして扱うこと（T-17・IDEM-10）。

    Python の UUID() は urn:uuid: 付き（45 文字）や {} 付き（38 文字）も通すので、
    そのまま 36 文字の列に入れると 500 になる（セルフレビューで気づいた）。
    標準の書き方に揃えてから保存する。
    """
    plain = str(uuid4())
    first = auth_client.post(
        "/cards", json={"name": "山田太郎"}, headers={"Idempotency-Key": f"urn:uuid:{plain}"}
    )
    second = auth_client.post(
        "/cards", json={"name": "山田太郎"}, headers={"Idempotency-Key": f"{{{plain}}}"}
    )
    third = auth_client.post(
        "/cards", json={"name": "山田太郎"}, headers={"Idempotency-Key": plain}
    )

    assert first.status_code == 201, first.text
    assert second.json()["id"] == first.json()["id"]
    assert third.json()["id"] == first.json()["id"]
    assert _card_count(db_session, name="山田太郎") == 1
    # 保存されるのはハイフン入りの 36 文字
    assert list(db_session.scalars(select(IdempotencyKey.key)).all()) == [plain]


def test_a_stuck_in_progress_row_is_retried(auth_client: TestClient, db_session: Session) -> None:
    """「処理中」のまま 5 分を過ぎた行は、初回として処理し直されること（T-18・IDEM-23）。

    何を再現しているか:
        キーを確保してから完了を記録するまでの間にプロセスが落ちると、
        行が処理中のまま残る。期限（30 日）だけで判断していたときは、
        同じキーでの再送が 30 日間ずっと 409 in_progress になっていた。
    """
    headers = _key()
    created = auth_client.post("/cards", json={"name": "山田太郎"}, headers=headers)
    assert created.status_code == 201, created.text
    # 「確保したが完了していない」状態を、5 分より前に受け付けた形で作る
    db_session.execute(
        update(IdempotencyKey)
        .where(IdempotencyKey.key == headers["Idempotency-Key"])
        .values(
            completed_at=None,
            resource_id=None,
            resource_kind=None,
            response_status=None,
            created_at=datetime.now(UTC) - timedelta(minutes=6),
        )
    )
    db_session.commit()

    response = auth_client.post("/cards", json={"name": "山田太郎"}, headers=headers)

    assert response.status_code == 201, response.text
    assert response.json()["id"] != created.json()["id"]


def test_retry_after_is_exposed_to_browsers(auth_client: TestClient, db_session: Session) -> None:
    """409 の Retry-After がブラウザから読めること（T-19・IDEM-14）。

    ブラウザは既定で、安全な 6 つ以外のレスポンスヘッダを JavaScript に見せない。
    Access-Control-Expose-Headers に載っていないと、待ち時間を読めない。
    """
    headers = _key()
    auth_client.post("/cards", json={"name": "山田太郎"}, headers=headers)
    db_session.execute(
        update(IdempotencyKey)
        .where(IdempotencyKey.key == headers["Idempotency-Key"])
        .values(completed_at=None, resource_id=None, resource_kind=None, response_status=None)
    )
    db_session.commit()

    response = auth_client.post(
        "/cards",
        json={"name": "山田太郎"},
        headers={**headers, "Origin": "http://localhost:19006"},
    )

    assert response.status_code == 409, response.text
    assert response.headers["Retry-After"] == "1"
    exposed = response.headers["access-control-expose-headers"]
    assert "Retry-After" in exposed
