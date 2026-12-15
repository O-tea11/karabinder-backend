"""メモ（notes）の API のテスト。

Issue #15 の完了条件と、仕様書 docs/specs/notes.md（NOTE-01〜NOTE-18）に対応する。

    POST   /cards/{card_id}/notes   追加
    PATCH  /notes/{note_id}         編集
    DELETE /notes/{note_id}         削除
    GET    /cards/{card_id}         応答に notes が含まれる

一覧のエンドポイントは作っていない（名刺の詳細に含めて返すため。NOTE-11）。
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.auth_helpers import LoggedInUser, log_in_new_user


@pytest.fixture
def other(client: TestClient) -> LoggedInUser:
    """「他のユーザー」。headers=other.headers を付けて呼ぶ。"""
    return log_in_new_user(client, "other@example.com")


@pytest.fixture
def card_id(auth_client: TestClient) -> int:
    """ログイン中のユーザーの名刺を 1 枚用意する。"""
    response = auth_client.post("/cards", json={"name": "山田太郎"})
    assert response.status_code == 201, response.text
    created: int = response.json()["id"]
    return created


def _add(client: TestClient, card_id: int, body: str = "来月の展示会で再会予定") -> dict[str, Any]:
    """メモを 1 件追加して、レスポンスの中身を返す。"""
    response = client.post(f"/cards/{card_id}/notes", json={"body": body})
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


def _notes(client: TestClient, card_id: int) -> list[dict[str, Any]]:
    """名刺の詳細からメモの配列を取り出す。"""
    response = client.get(f"/cards/{card_id}")
    assert response.status_code == 200, response.text
    notes: list[dict[str, Any]] = response.json()["notes"]
    return notes


# ================================================================ 追加（POST）


def test_add_note(auth_client: TestClient, card_id: int) -> None:
    """メモを追加でき、201 と登録結果が返ること。"""
    response = auth_client.post(f"/cards/{card_id}/notes", json={"body": "◯◯さんの紹介"})

    assert response.status_code == 201
    body = response.json()
    assert isinstance(body["id"], int)
    assert body["card_id"] == card_id
    assert body["body"] == "◯◯さんの紹介"
    assert body["created_at"] is not None


def test_add_note_strips_whitespace(auth_client: TestClient, card_id: int) -> None:
    """本文の前後の空白が取り除かれること。"""
    created = _add(auth_client, card_id, "  来月の展示会で再会予定  ")

    assert created["body"] == "来月の展示会で再会予定"


def test_add_note_without_body_returns_422(auth_client: TestClient, card_id: int) -> None:
    """本文を送らない場合は 422 が返ること。"""
    response = auth_client.post(f"/cards/{card_id}/notes", json={})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "body"]


def test_add_note_with_empty_body_returns_422(auth_client: TestClient, card_id: int) -> None:
    """本文が空文字・空白だけの場合は 422 が返ること。

    空のメモは一覧に空行が並ぶだけで、消す操作が増える。
    """
    assert auth_client.post(f"/cards/{card_id}/notes", json={"body": ""}).status_code == 422
    assert auth_client.post(f"/cards/{card_id}/notes", json={"body": "   "}).status_code == 422


def test_add_note_with_too_long_body_returns_422(auth_client: TestClient, card_id: int) -> None:
    """本文が 10,000 文字を超える場合は 422 が返ること（境界値も確認）。

    DB の列は text（上限なし）だが、名刺の詳細にメモを含めるため
    API 側で上限を設けている（NOTE-02）。
    """
    too_long = auth_client.post(f"/cards/{card_id}/notes", json={"body": "あ" * 10_001})
    assert too_long.status_code == 422
    assert too_long.json()["detail"][0]["loc"] == ["body", "body"]

    ok = auth_client.post(f"/cards/{card_id}/notes", json={"body": "あ" * 10_000})
    assert ok.status_code == 201


def test_add_note_to_missing_card_returns_404(auth_client: TestClient) -> None:
    """存在しない名刺には追加できないこと。"""
    response = auth_client.post("/cards/999999/notes", json={"body": "メモ"})

    assert response.status_code == 404
    assert "999999" in response.json()["detail"]


def test_add_note_ignores_card_id_in_body(auth_client: TestClient, card_id: int) -> None:
    """本文に card_id を書いても無視され、URL の名刺に付くこと（Mass Assignment の確認）。"""
    response = auth_client.post(
        f"/cards/{card_id}/notes",
        json={"body": "メモ", "card_id": 999999},
    )

    assert response.status_code == 201
    assert response.json()["card_id"] == card_id


# ================================================================ 名刺の詳細に含まれる


def test_card_detail_includes_notes(auth_client: TestClient, card_id: int) -> None:
    """名刺の詳細にメモが含まれること（Issue #15 の完了条件）。"""
    _add(auth_client, card_id, "◯◯さんの紹介")

    notes = _notes(auth_client, card_id)

    assert [note["body"] for note in notes] == ["◯◯さんの紹介"]
    assert notes[0]["card_id"] == card_id


def test_card_detail_notes_are_newest_first(auth_client: TestClient, card_id: int) -> None:
    """メモが登録の新しい順に並ぶこと。

    メモには「会った日時」が無いので、会話記録とは違い created_at の降順。
    並び順を指定しないと DB の都合になり、実行ごとに変わりうる（Issue #7）。
    """
    for body in ("1 番目", "2 番目", "3 番目"):
        _add(auth_client, card_id, body)

    notes = _notes(auth_client, card_id)

    assert [note["body"] for note in notes] == ["3 番目", "2 番目", "1 番目"]


def test_card_detail_without_notes_returns_empty_list(
    auth_client: TestClient, card_id: int
) -> None:
    """メモが 0 件でも、項目を省略せず空の配列が入ること。"""
    assert _notes(auth_client, card_id) == []


def test_card_detail_only_includes_its_own_notes(auth_client: TestClient, card_id: int) -> None:
    """他の名刺のメモが混ざらないこと。"""
    other_card = auth_client.post("/cards", json={"name": "佐藤花子"}).json()["id"]
    _add(auth_client, card_id, "山田さんのメモ")
    _add(auth_client, other_card, "佐藤さんのメモ")

    assert [note["body"] for note in _notes(auth_client, card_id)] == ["山田さんのメモ"]


def test_card_list_does_not_include_notes(auth_client: TestClient, card_id: int) -> None:
    """一覧（GET /cards）にはメモを含めないこと。

    会話記録と同じで、一覧で要るのは「誰がいるか」だけ。
    """
    _add(auth_client, card_id)

    body = auth_client.get("/cards").json()

    assert "notes" not in body[0]


# ================================================================ 編集（PATCH）


def test_update_note(auth_client: TestClient, card_id: int) -> None:
    """メモの本文を更新できること。"""
    created = _add(auth_client, card_id, "古い内容")

    response = auth_client.patch(f"/notes/{created['id']}", json={"body": "新しい内容"})

    assert response.status_code == 200
    assert response.json()["body"] == "新しい内容"
    assert response.json()["card_id"] == card_id


def test_update_note_with_empty_body_returns_422(auth_client: TestClient, card_id: int) -> None:
    """本文を空文字・空白だけにしようとすると 422 が返ること。"""
    note_id = _add(auth_client, card_id)["id"]

    assert auth_client.patch(f"/notes/{note_id}", json={"body": ""}).status_code == 422
    assert auth_client.patch(f"/notes/{note_id}", json={"body": "   "}).status_code == 422


def test_update_note_with_null_body_returns_422(auth_client: TestClient, card_id: int) -> None:
    """本文に null を送ると 422 が返ること。

    列が NOT NULL なので、ここで弾かないと UPDATE が失敗して 500 になる。
    """
    note_id = _add(auth_client, card_id)["id"]

    response = auth_client.patch(f"/notes/{note_id}", json={"body": None})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "body"]


def test_update_note_with_empty_json_changes_nothing(auth_client: TestClient, card_id: int) -> None:
    """空の JSON を送っても 200 で、何も変わらないこと。"""
    created = _add(auth_client, card_id)

    response = auth_client.patch(f"/notes/{created['id']}", json={})

    assert response.status_code == 200
    assert response.json() == created


def test_update_missing_note_returns_404(auth_client: TestClient) -> None:
    """存在しないメモの編集は 404 になること（新規作成はしない）。"""
    response = auth_client.patch("/notes/999999", json={"body": "メモ"})

    assert response.status_code == 404
    assert "999999" in response.json()["detail"]


# ================================================================ 削除（DELETE）


def test_delete_note(auth_client: TestClient, card_id: int) -> None:
    """削除できると 204 が返り、本文が空であること。"""
    created = _add(auth_client, card_id)

    response = auth_client.delete(f"/notes/{created['id']}")

    assert response.status_code == 204
    assert response.content == b""
    assert _notes(auth_client, card_id) == []


def test_delete_note_keeps_the_card(auth_client: TestClient, card_id: int) -> None:
    """メモを消しても名刺は残ること。"""
    created = _add(auth_client, card_id)

    auth_client.delete(f"/notes/{created['id']}")

    assert auth_client.get(f"/cards/{card_id}").status_code == 200


def test_delete_note_twice_returns_404(auth_client: TestClient, card_id: int) -> None:
    """同じメモを 2 回削除すると、2 回目は 404 になること。"""
    created = _add(auth_client, card_id)

    assert auth_client.delete(f"/notes/{created['id']}").status_code == 204
    assert auth_client.delete(f"/notes/{created['id']}").status_code == 404


def test_deleting_a_card_deletes_its_notes(auth_client: TestClient, card_id: int) -> None:
    """名刺を削除すると、そのメモも API から見えなくなること（ON DELETE CASCADE）。"""
    created = _add(auth_client, card_id)

    assert auth_client.delete(f"/cards/{card_id}").status_code == 204

    assert auth_client.patch(f"/notes/{created['id']}", json={}).status_code == 404
    assert auth_client.delete(f"/notes/{created['id']}").status_code == 404


# ================================================================ ログインと持ち主


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/cards/1/notes"),
        ("PATCH", "/notes/1"),
        ("DELETE", "/notes/1"),
    ],
)
def test_requires_login(client: TestClient, method: str, path: str) -> None:
    """未ログインではすべて 401 になること。"""
    response = client.request(method, path, json={"body": "メモ"})

    assert response.status_code == 401


def test_cannot_add_note_to_another_users_card(
    auth_client: TestClient, other: LoggedInUser, card_id: int
) -> None:
    """他のユーザーの名刺にメモを追加できないこと（403 ではなく 404）。"""
    response = auth_client.post(
        f"/cards/{card_id}/notes",
        json={"body": "メモ"},
        headers=other.headers,
    )

    assert response.status_code == 404


def test_cannot_update_another_users_note(
    auth_client: TestClient, other: LoggedInUser, card_id: int
) -> None:
    """他のユーザーのメモを編集できないこと。

    メモは持ち主を持たないため、名刺をたどって確かめている
    （crud 側で cards と JOIN している）。
    """
    created = _add(auth_client, card_id, "元の内容")

    response = auth_client.patch(
        f"/notes/{created['id']}",
        json={"body": "書き換え"},
        headers=other.headers,
    )

    assert response.status_code == 404
    assert _notes(auth_client, card_id)[0]["body"] == "元の内容"


def test_cannot_delete_another_users_note(
    auth_client: TestClient, other: LoggedInUser, card_id: int
) -> None:
    """他のユーザーのメモを削除できないこと。"""
    created = _add(auth_client, card_id)

    response = auth_client.delete(f"/notes/{created['id']}", headers=other.headers)

    assert response.status_code == 404
    assert len(_notes(auth_client, card_id)) == 1


# ================================================================ OpenAPI


def test_openapi_contains_note_endpoints(auth_client: TestClient) -> None:
    """OpenAPI 仕様に 3 本が載り、詳細に notes が含まれること。"""
    schema = auth_client.get("/openapi.json").json()

    nested = schema["paths"]["/cards/{card_id}/notes"]["post"]
    assert "201" in nested["responses"]
    assert "404" in nested["responses"]
    assert nested["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "/NoteCreate"
    )

    flat = schema["paths"]["/notes/{note_id}"]
    assert "404" in flat["patch"]["responses"]
    assert "204" in flat["delete"]["responses"]
    assert "content" not in flat["delete"]["responses"]["204"]

    # 入力に card_id が無く、出力にはある
    assert "card_id" not in schema["components"]["schemas"]["NoteCreate"]["properties"]
    assert "card_id" not in schema["components"]["schemas"]["NoteUpdate"]["properties"]
    assert "card_id" in schema["components"]["schemas"]["NoteRead"]["properties"]

    # 詳細の形に notes があり、必須の項目になっている（0 件でも空の配列を返すため）
    detail = schema["components"]["schemas"]["CardDetailRead"]
    assert detail["properties"]["notes"]["items"]["$ref"].endswith("/NoteRead")
    assert "notes" in detail["required"]
    assert "notes" not in schema["components"]["schemas"]["CardRead"]["properties"]
