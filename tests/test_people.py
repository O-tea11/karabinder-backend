"""人物（people）の API のテスト。

仕様書 docs/specs/people.md の PSN-03・PSN-17・PSN-19〜PSN-27・PSN-41 に対応する。

名刺を 1 人にまとめるのに DB を直接触っている理由:
    まとめる API（PATCH /cards/{card_id}/person）は次の Issue の範囲ではなく、
    このファイルでは「まとまっている人物を読めること」だけを確かめたい。
    API ができたら _group_under で置き換える。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.models.card import Card
from tests.auth_helpers import LoggedInUser, log_in_new_user


@pytest.fixture
def other(client: TestClient) -> LoggedInUser:
    return log_in_new_user(client, "other@example.com")


@contextmanager
def count_selects() -> Iterator[list[str]]:
    """この中で実行された SELECT 文を数える（tests/test_cards_last_met.py と同じ仕組み）。"""
    statements: list[str] = []

    def before_cursor_execute(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(Engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(Engine, "before_cursor_execute", before_cursor_execute)


def _create_card(client: TestClient, name: str, **fields: Any) -> dict[str, Any]:
    response = client.post("/cards", json={"name": name, **fields})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def _group_under(db_session: Session, person_id: int, *card_ids: int) -> None:
    """指定した名刺を 1 人の人物にまとめる（まとめる API ができるまでの代わり）。

    空になった人物の行はそのまま残す。この関数の目的は
    「1 人に複数の名刺がある状態」を作ることだけで、
    名刺 0 枚の人物を消すこと（PSN-06）は実装側のテストで確かめる。
    """
    db_session.execute(update(Card).where(Card.id.in_(card_ids)).values(person_id=person_id))
    db_session.commit()


def test_create_card_creates_a_person(auth_client: TestClient) -> None:
    """PSN-41: 登録した名刺には人物が 1 人作られ、その person_id が返る。"""
    response = auth_client.post("/cards", json={"name": "見本太郎"})

    assert response.status_code == 201, response.text
    assert response.json()["person_id"] >= 1


def test_two_cards_with_the_same_name_get_different_people(auth_client: TestClient) -> None:
    """PSN-03: 同姓同名でも、サーバーが勝手に同じ人物へまとめない。

    まとめるかどうかは利用者が決める。同姓同名の別人を勝手にまとめると、
    別の会社の会話記録が 1 人の履歴に混ざってしまう。
    """
    first = auth_client.post("/cards", json={"name": "見本太郎"}).json()
    second = auth_client.post("/cards", json={"name": "見本太郎"}).json()

    assert first["person_id"] != second["person_id"]


def test_person_id_is_in_every_card_response(auth_client: TestClient) -> None:
    """PSN-17: 登録・一覧・取得・編集のどの応答にも person_id が入る。"""
    created = auth_client.post("/cards", json={"name": "見本太郎"}).json()

    listed = auth_client.get("/cards").json()
    detail = auth_client.get(f"/cards/{created['id']}").json()
    updated = auth_client.patch(f"/cards/{created['id']}", json={"company": "見本商事"}).json()

    assert listed[0]["person_id"] == created["person_id"]
    assert detail["person_id"] == created["person_id"]
    assert updated["person_id"] == created["person_id"]


def test_card_read_openapi_requires_person_id(client: TestClient) -> None:
    """PSN-43: フロントの型生成の前提（person_id は必ず入る）を固定する。

    既定値を付けると OpenAPI の required から外れ、生成される型が
    person_id?: number になってしまう（CardRead の last_met_at と同じ理由）。
    """
    schema = client.get("/openapi.json").json()["components"]["schemas"]["CardRead"]

    assert "person_id" in schema["required"]


# ================================================ 人物の履歴（GET /people/{person_id}）


def test_get_person_returns_its_cards(auth_client: TestClient, db_session: Session) -> None:
    """PSN-19・PSN-20・PSN-23: 人物に属する名刺を、会話記録・メモ・タグつきで返す。"""
    first = _create_card(auth_client, "見本太郎")
    second = _create_card(auth_client, "見本太郎（旧名刺）")
    person_id = first["person_id"]
    _group_under(db_session, person_id, first["id"], second["id"])
    auth_client.post(
        f"/cards/{first['id']}/conversations", json={"met_at": "2026-12-08T10:00:00+09:00"}
    )
    auth_client.post(f"/cards/{first['id']}/notes", json={"body": "見本のメモ"})

    response = auth_client.get(f"/people/{person_id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == person_id
    assert {card["id"] for card in body["cards"]} == {first["id"], second["id"]}
    newest = next(card for card in body["cards"] if card["id"] == first["id"])
    assert len(newest["conversations"]) == 1
    assert [note["body"] for note in newest["notes"]] == ["見本のメモ"]
    assert newest["tags"] == []


def test_person_cards_are_ordered_by_captured_at_then_id(
    auth_client: TestClient, db_session: Session
) -> None:
    """PSN-21: 撮影日時（未設定なら登録日時）の降順、同時刻のときは名刺 ID の降順。

    登録順と期待する順番をわざとずらしてある（「登録の逆順」で通らないように）。
    """
    middle = _create_card(auth_client, "撮影 12/03", captured_at="2026-12-03T10:00:00+09:00")
    oldest = _create_card(auth_client, "撮影 12/01", captured_at="2026-12-01T10:00:00+09:00")
    undated_first = _create_card(auth_client, "撮影日時なし 1")
    undated_second = _create_card(auth_client, "撮影日時なし 2")
    person_id = middle["person_id"]
    _group_under(
        db_session,
        person_id,
        middle["id"],
        oldest["id"],
        undated_first["id"],
        undated_second["id"],
    )

    body = auth_client.get(f"/people/{person_id}").json()

    assert [card["id"] for card in body["cards"]] == [
        undated_second["id"],
        undated_first["id"],
        middle["id"],
        oldest["id"],
    ]


def test_person_conversations_are_ordered_by_met_at(
    auth_client: TestClient, db_session: Session
) -> None:
    """PSN-22: 各名刺の会話記録は、会った日時の降順で返る。"""
    card = _create_card(auth_client, "見本太郎")
    for met_at in (
        "2026-12-08T10:00:00+09:00",
        "2026-12-15T10:00:00+09:00",
        "2026-12-01T10:00:00+09:00",
    ):
        auth_client.post(f"/cards/{card['id']}/conversations", json={"met_at": met_at})
    _group_under(db_session, card["person_id"], card["id"])

    body = auth_client.get(f"/people/{card['person_id']}").json()

    met_ats = [
        datetime.fromisoformat(conversation["met_at"])
        for conversation in body["cards"][0]["conversations"]
    ]
    assert met_ats == sorted(met_ats, reverse=True)


def test_unknown_person_returns_404(auth_client: TestClient) -> None:
    """PSN-24: 存在しない人物の ID では 404 を返す。"""
    response = auth_client.get("/people/999999")

    assert response.status_code == 404
    assert response.json() == {"detail": "人物が見つかりません (id=999999)"}


def test_other_users_person_returns_404(
    auth_client: TestClient, client: TestClient, other: LoggedInUser
) -> None:
    """PSN-24・PSN-38: 他のユーザーの人物は、存在しない場合と同じ 404 にする。

    403 にしない理由: 「その ID の人物は在る」ことを知らせないため（CARD-47 と同じ）。
    """
    theirs = client.post("/cards", json={"name": "他人の名刺"}, headers=other.headers).json()

    response = auth_client.get(f"/people/{theirs['person_id']}")

    assert response.status_code == 404
    assert response.json() == {"detail": f"人物が見つかりません (id={theirs['person_id']})"}


@pytest.mark.parametrize("path", ["/people/abc", "/people/0", "/people/-1"])
def test_invalid_person_id_returns_422(auth_client: TestClient, path: str) -> None:
    """PSN-25: person_id が整数でない場合と 1 未満の場合は 422。"""
    assert auth_client.get(path).status_code == 422


def test_get_person_requires_login(client: TestClient) -> None:
    """PSN-26: 未ログインでは 401。"""
    response = client.get("/people/1")

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_get_person_rejects_invalid_token(client: TestClient) -> None:
    """PSN-26: 不正なトークンでも 401。"""
    assert (
        client.get("/people/1", headers={"Authorization": "Bearer not-a-token"}).status_code == 401
    )


def test_query_count_does_not_grow_with_the_number_of_cards(
    auth_client: TestClient, db_session: Session
) -> None:
    """PSN-27: 人物に属する名刺が増えても、発行される SQL の本数が変わらない。

    ここが本物の N+1 になりうる場所:
        名刺 1 枚ごとに会話記録・メモ・タグを読む実装にすると、
        名刺 3 枚で問い合わせが 6 回増える。selectinload で入れ子にまとめて
        読んでいれば、名刺が 1 枚でも 3 枚でも SQL の本数は変わらない。
    """
    first = _create_card(auth_client, "1 枚目")
    person_id = first["person_id"]
    _group_under(db_session, person_id, first["id"])
    auth_client.post(
        f"/cards/{first['id']}/conversations", json={"met_at": "2026-12-01T10:00:00+09:00"}
    )
    with count_selects() as few:
        assert len(auth_client.get(f"/people/{person_id}").json()["cards"]) == 1

    others = [_create_card(auth_client, f"{i} 枚目") for i in (2, 3)]
    for card in others:
        auth_client.post(
            f"/cards/{card['id']}/conversations", json={"met_at": "2026-12-02T10:00:00+09:00"}
        )
    _group_under(db_session, person_id, *[card["id"] for card in others])
    with count_selects() as many:
        assert len(auth_client.get(f"/people/{person_id}").json()["cards"]) == 3

    assert len(many) == len(few), (
        f"名刺の枚数で SELECT の数が変わっている（1 枚: {len(few)}、3 枚: {len(many)}）。"
        "N+1 になっていないか確認する"
    )


def test_get_person_is_in_openapi(client: TestClient) -> None:
    """PSN-43: フロントの型生成の前提として、エンドポイントと応答の形を固定する。"""
    schema = client.get("/openapi.json").json()

    operation = schema["paths"]["/people/{person_id}"]["get"]
    assert operation["security"] == [{"OAuth2PasswordBearer": []}]
    assert "404" in operation["responses"]
    person_read = schema["components"]["schemas"]["PersonRead"]
    assert set(person_read["required"]) == {"id", "cards"}
