"""人物（people）の API のテスト。

仕様書 docs/specs/people.md の PSN-03・PSN-17・PSN-41 に対応する。
GET /people/{person_id} そのもののテストは、このファイルに後から足す。
"""

from fastapi.testclient import TestClient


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
