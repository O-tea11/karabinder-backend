"""名刺を削除したときの会話の残り方のテスト（Issue #67）。

仕様書 docs/specs/conversation-participants.md の PART-12・PART-31、T-12〜T-16 に対応する。

#67 より前との違い:
    名刺を消すと、その名刺の会話記録も消えていた（CONV-05 の ON DELETE CASCADE）。
    複数人の会話を扱えるようにしたので、消えるのは参加関係だけにし、
    参加者が 0 人になる会話があるときは確認を求める（409）。
"""

from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.models.conversation import Conversation
from app.models.conversation_participant import ConversationParticipant

MET_AT = "2026-12-15T10:30:00+09:00"


def _card(client: TestClient, name: str) -> int:
    response = client.post("/cards", json={"name": name})
    assert response.status_code == 201, response.text
    created: int = response.json()["id"]
    return created


def _conversation(client: TestClient, card_id: int) -> int:
    response = client.post(f"/cards/{card_id}/conversations", json={"met_at": MET_AT})
    assert response.status_code == 201, response.text
    created: int = response.json()["id"]
    return created


def _add_participant(client: TestClient, conversation_id: int, *, now: list[int]) -> None:
    response = client.put(
        f"/conversations/{conversation_id}/participants",
        json={"expected_card_ids": now[:-1], "card_ids": now},
    )
    assert response.status_code == 200, response.text


def test_deleting_the_last_participant_is_refused_with_the_conversation_ids(
    auth_client: TestClient,
) -> None:
    """参加者が 0 人になる会話があると 409 で会話 ID が返ること（T-12）。"""
    card_id = _card(auth_client, "山田太郎")
    conversation_id = _conversation(auth_client, card_id)

    response = auth_client.delete(f"/cards/{card_id}")

    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "last_participant"
    assert body["conversation_ids"] == [conversation_id]
    # 名刺も会話も残っている
    assert auth_client.get(f"/cards/{card_id}").status_code == 200
    assert auth_client.get(f"/conversations/{conversation_id}").status_code == 200


def test_confirmed_delete_keeps_the_conversation_as_unassigned(auth_client: TestClient) -> None:
    """keep_unassigned=true なら削除でき、会話は未割当として残ること（T-13）。"""
    card_id = _card(auth_client, "山田太郎")
    conversation_id = _conversation(auth_client, card_id)

    response = auth_client.delete(f"/cards/{card_id}?keep_unassigned=true")

    assert response.status_code == 204, response.text
    assert auth_client.get(f"/cards/{card_id}").status_code == 404
    listed = auth_client.get("/conversations?unassigned=true").json()
    assert [c["id"] for c in listed] == [conversation_id]
    assert auth_client.get(f"/conversations/{conversation_id}").json()["card_id"] is None


def test_delete_succeeds_when_another_participant_remains(auth_client: TestClient) -> None:
    """他の参加者が残る会話しかなければ、確認なしで削除できること（T-14）。"""
    leaving = _card(auth_client, "山田太郎")
    staying = _card(auth_client, "佐藤花子")
    conversation_id = _conversation(auth_client, leaving)
    _add_participant(auth_client, conversation_id, now=[leaving, staying])

    response = auth_client.delete(f"/cards/{leaving}")

    assert response.status_code == 204, response.text
    # 会話は残り、残った参加者から開ける
    listed = auth_client.get(f"/cards/{staying}/conversations").json()
    assert [c["id"] for c in listed] == [conversation_id]
    assert auth_client.get(f"/conversations/{conversation_id}").json()["participant_card_ids"] == [
        staying
    ]


def test_conversation_without_participants_is_not_in_the_card_list(auth_client: TestClient) -> None:
    """未割当の会話は、どの名刺の一覧にも出ないこと（PART-13・PART-15）。"""
    card_id = _card(auth_client, "山田太郎")
    other = _card(auth_client, "佐藤花子")
    conversation_id = _conversation(auth_client, card_id)
    assert auth_client.delete(f"/cards/{card_id}?keep_unassigned=true").status_code == 204

    assert auth_client.get(f"/cards/{other}/conversations").json() == []
    # 持ち主は未割当の一覧から開ける
    assert auth_client.get(f"/conversations/{conversation_id}").status_code == 200


def test_raw_sql_delete_removes_only_the_participation(
    auth_client: TestClient, db_session: Session
) -> None:
    """生の SQL で名刺を消しても、消えるのは参加関係だけであること（T-15・PART-02）。

    なぜ生の SQL で消すのか:
        API 経由の削除は、アプリ側の処理（参加者の数え方）も通る。
        ここでは ORM もアプリも通さずに DELETE を発行し、
        マイグレーションで付けた ON DELETE CASCADE の向きを確かめる。
        これが逆（会話まで消える）だと、ワーカーや psql から名刺を消したときに
        会話記録が黙って消える。
    """
    card_id = _card(auth_client, "山田太郎")
    conversation_id = _conversation(auth_client, card_id)

    db_session.execute(text("DELETE FROM cards WHERE id = :card_id"), {"card_id": card_id})
    db_session.flush()

    participations = db_session.scalar(
        select(func.count())
        .select_from(ConversationParticipant)
        .where(ConversationParticipant.card_id == card_id)
    )
    assert participations == 0
    assert db_session.get(Conversation, conversation_id) is not None


def test_deleting_the_conversation_removes_the_participation(
    auth_client: TestClient, db_session: Session
) -> None:
    """会話を削除すると参加関係も消えること（T-16・PART-02）。"""
    card_id = _card(auth_client, "山田太郎")
    conversation_id = _conversation(auth_client, card_id)

    assert auth_client.delete(f"/conversations/{conversation_id}").status_code == 204

    remaining = db_session.scalar(
        select(func.count())
        .select_from(ConversationParticipant)
        .where(ConversationParticipant.conversation_id == conversation_id)
    )
    assert remaining == 0
    # 名刺は残る（会話を消しても相手は消さない。CONV-25）
    assert auth_client.get(f"/cards/{card_id}").status_code == 200
