"""会話記録の API のテスト。

Issue #12 の完了条件と、仕様書 docs/specs/conversations.md 第 5 章
（CONV-10〜CONV-22）に対応する。

    POST   /cards/{card_id}/conversations   追加
    GET    /cards/{card_id}/conversations   一覧（新しい順）
    PATCH  /conversations/{id}              編集
    DELETE /conversations/{id}              削除

名刺の API はログインが必要なので（CARD-44）、auth_client を使う。
会話記録も同じくログインが必要で、他人の名刺・会話記録は 404 になる。
"""

from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.auth_helpers import LoggedInUser, log_in_new_user

MET_AT = "2026-12-08T10:30:00+09:00"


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


def _add(client: TestClient, card_id: int, **fields: Any) -> dict[str, Any]:
    """会話記録を 1 件追加して、レスポンスの中身を返す。"""
    payload = {"met_at": MET_AT, **fields}
    response = client.post(f"/cards/{card_id}/conversations", json=payload)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


# ================================================================ 追加（POST）


def test_add_conversation_with_met_at_only(auth_client: TestClient, card_id: int) -> None:
    """会った日時だけで追加でき、201 と登録結果が返ること。

    録音を始めた時点では文字起こしも要約も無いので、
    これができないと「後から埋める」使い方ができない。
    """
    response = auth_client.post(f"/cards/{card_id}/conversations", json={"met_at": MET_AT})

    assert response.status_code == 201
    body = response.json()
    assert isinstance(body["id"], int)
    assert body["card_id"] == card_id
    assert datetime.fromisoformat(body["met_at"]) == datetime.fromisoformat(MET_AT)
    assert body["event_name"] is None
    assert body["transcript"] is None
    assert body["summary"] is None
    assert body["created_at"] is not None


def test_add_conversation_with_all_fields(auth_client: TestClient, card_id: int) -> None:
    """入力できる全項目を送ったときに、そのまま保存されて返ること。"""
    body = _add(
        auth_client,
        card_id,
        event_name="◯◯展示会",
        transcript="本日はありがとうございました。……",
        summary="新しい在庫管理の仕組みを探している",
    )

    assert body["event_name"] == "◯◯展示会"
    assert body["transcript"] == "本日はありがとうございました。……"
    assert body["summary"] == "新しい在庫管理の仕組みを探している"


def test_add_conversation_ignores_audio_in_body(auth_client: TestClient, card_id: int) -> None:
    """本文に録音の場所を書いても無視されること（#20）。

    録音のキーを書き込めるのはアップロードの API だけ（AUD-04）。
    入力で指定できると、保存していない音声のキーを書けてしまい、
    「録音があることになっているのに取れない」状態を作れる。
    """
    response = auth_client.post(
        f"/cards/{card_id}/conversations",
        json={
            "met_at": MET_AT,
            "audio_url": "/conversations/999/audio",
            "audio_key": "conversations/999/audio",
        },
    )

    assert response.status_code == 201
    # 録音が無いので null のまま
    assert response.json()["audio_url"] is None


def test_add_conversation_without_met_at_returns_422(auth_client: TestClient, card_id: int) -> None:
    """会った日時を送らない場合は 422 が返ること。"""
    response = auth_client.post(f"/cards/{card_id}/conversations", json={"event_name": "◯◯展示会"})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "met_at"]


def test_add_conversation_rejects_naive_met_at(auth_client: TestClient, card_id: int) -> None:
    """タイムゾーンのない日時は 422 になること。

    オフセットの無い値は DB のタイムゾーン設定で解釈されるため、
    意図とずれた時刻が保存される（名刺の captured_at と同じ理由）。
    """
    response = auth_client.post(
        f"/cards/{card_id}/conversations", json={"met_at": "2026-12-08T10:30:00"}
    )

    assert response.status_code == 422
    detail = response.json()["detail"][0]
    assert detail["loc"] == ["body", "met_at"]
    assert "timezone" in detail["msg"].lower()


def test_add_conversation_to_missing_card_returns_404(auth_client: TestClient) -> None:
    """存在しない名刺には追加できないこと。"""
    response = auth_client.post("/cards/999999/conversations", json={"met_at": MET_AT})

    assert response.status_code == 404
    assert "999999" in response.json()["detail"]


def test_add_conversation_ignores_card_id_in_body(auth_client: TestClient, card_id: int) -> None:
    """本文に card_id を書いても無視され、URL の名刺に付くこと。

    ConversationCreate に card_id が無いため、送られても使われない。
    これが効いていないと、他人の名刺の id を本文に書いて
    書き込めてしまう（Mass Assignment）。
    """
    response = auth_client.post(
        f"/cards/{card_id}/conversations",
        json={"met_at": MET_AT, "card_id": 999999},
    )

    assert response.status_code == 201
    assert response.json()["card_id"] == card_id


# ================================================================ 一覧（GET）


def test_list_conversations_returns_empty_list(auth_client: TestClient, card_id: int) -> None:
    """会話記録が 0 件のときは、空の配列が返ること（404 ではない）。

    「この名刺の会話記録の一覧」は名刺がある限り存在していて、
    中身が空であるだけ。
    """
    response = auth_client.get(f"/cards/{card_id}/conversations")

    assert response.status_code == 200
    assert response.json() == []


def test_list_conversations_returns_newest_first(auth_client: TestClient, card_id: int) -> None:
    """会話記録が新しい順（met_at の降順）に返ること。

    登録した順ではなく met_at で並ぶ。
    過去の会話を後から入力することがあるため。
    """
    _add(auth_client, card_id, met_at="2026-12-01T10:00:00+09:00", event_name="1 回目")
    _add(auth_client, card_id, met_at="2026-12-15T10:00:00+09:00", event_name="3 回目")
    _add(auth_client, card_id, met_at="2026-12-08T10:00:00+09:00", event_name="2 回目")

    response = auth_client.get(f"/cards/{card_id}/conversations")

    assert response.status_code == 200
    assert [c["event_name"] for c in response.json()] == ["3 回目", "2 回目", "1 回目"]


def test_list_conversations_only_for_that_card(auth_client: TestClient, card_id: int) -> None:
    """他の名刺の会話記録が混ざらないこと。"""
    other_card = auth_client.post("/cards", json={"name": "佐藤花子"}).json()["id"]
    _add(auth_client, card_id, event_name="山田さんとの会話")
    _add(auth_client, other_card, event_name="佐藤さんとの会話")

    response = auth_client.get(f"/cards/{card_id}/conversations")

    assert [c["event_name"] for c in response.json()] == ["山田さんとの会話"]


def test_list_conversations_omits_transcript(auth_client: TestClient, card_id: int) -> None:
    """一覧に文字起こしが含まれないこと。

    transcript は上限のない列なので、一覧に載せると応答の大きさに
    上限が無くなる（5 万文字 × 20 件で約 3.0 MB）。
    一覧で読むのは要約なので、全文は 1 件取得で返す。
    """
    _add(auth_client, card_id, transcript="あ" * 1000, summary="要約")

    body = auth_client.get(f"/cards/{card_id}/conversations").json()

    assert "transcript" not in body[0]
    assert body[0]["summary"] == "要約"  # 要約は含まれる


def test_get_conversation_returns_transcript(auth_client: TestClient, card_id: int) -> None:
    """1 件取得では文字起こしの全文が返ること。"""
    created = _add(
        auth_client, card_id, transcript="本日はありがとうございました。", summary="要約"
    )

    response = auth_client.get(f"/conversations/{created['id']}")

    assert response.status_code == 200
    body = response.json()
    assert body["transcript"] == "本日はありがとうございました。"
    assert body["id"] == created["id"]
    assert body["card_id"] == card_id


def test_get_missing_conversation_returns_404(auth_client: TestClient) -> None:
    """存在しない会話記録の 1 件取得は 404 になること。"""
    response = auth_client.get("/conversations/999999")

    assert response.status_code == 404
    assert "999999" in response.json()["detail"]


def test_cannot_get_another_users_conversation(
    auth_client: TestClient, other: LoggedInUser, card_id: int
) -> None:
    """他のユーザーの会話記録は 1 件取得できないこと。"""
    created = _add(auth_client, card_id, transcript="秘密の会話")

    response = auth_client.get(f"/conversations/{created['id']}", headers=other.headers)

    assert response.status_code == 404


def test_list_conversations_of_missing_card_returns_404(auth_client: TestClient) -> None:
    """存在しない名刺の一覧は 404 になること（空の配列ではない）。

    名刺そのものが無い場合は「一覧という資源も無い」ので 404。
    0 件（200 と []）と区別する。
    """
    response = auth_client.get("/cards/999999/conversations")

    assert response.status_code == 404


# ================================================================ 編集（PATCH）


def test_update_conversation_changes_only_sent_fields(
    auth_client: TestClient, card_id: int
) -> None:
    """送った項目だけが更新されること。

    文字起こしや要約を後から埋める使い方を想定している。
    """
    created = _add(auth_client, card_id, event_name="◯◯展示会")

    response = auth_client.patch(
        f"/conversations/{created['id']}",
        json={"summary": "在庫管理の課題を聞いた"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["summary"] == "在庫管理の課題を聞いた"
    # 送らなかった項目は元のまま
    assert body["event_name"] == "◯◯展示会"
    assert body["met_at"] == created["met_at"]
    assert body["card_id"] == card_id


def test_update_conversation_can_clear_optional_field(
    auth_client: TestClient, card_id: int
) -> None:
    """null を送れば任意の項目は空にできること。"""
    created = _add(auth_client, card_id, event_name="◯◯展示会")

    response = auth_client.patch(f"/conversations/{created['id']}", json={"event_name": None})

    assert response.status_code == 200
    assert response.json()["event_name"] is None


def test_update_conversation_with_null_met_at_returns_422(
    auth_client: TestClient, card_id: int
) -> None:
    """met_at に null を送ると 422 になること。

    列が NOT NULL なので、ここで弾かないと UPDATE が失敗して
    原因の分からない 500 になる。
    """
    created = _add(auth_client, card_id)

    response = auth_client.patch(f"/conversations/{created['id']}", json={"met_at": None})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "met_at"]


def test_update_conversation_with_empty_body_changes_nothing(
    auth_client: TestClient, card_id: int
) -> None:
    """空の JSON を送っても 200 で、何も変わらないこと。"""
    created = _add(auth_client, card_id, event_name="◯◯展示会")

    response = auth_client.patch(f"/conversations/{created['id']}", json={})

    assert response.status_code == 200
    assert response.json() == created


def test_update_missing_conversation_returns_404(auth_client: TestClient) -> None:
    """存在しない会話記録の編集は 404 になること（新規作成はしない）。"""
    response = auth_client.patch("/conversations/999999", json={"summary": "要約"})

    assert response.status_code == 404
    assert "999999" in response.json()["detail"]


# ================================================================ 削除（DELETE）


def test_delete_conversation_returns_204(auth_client: TestClient, card_id: int) -> None:
    """削除できると 204 が返り、本文が空であること。"""
    created = _add(auth_client, card_id)

    response = auth_client.delete(f"/conversations/{created['id']}")

    assert response.status_code == 204
    assert response.content == b""


def test_delete_conversation_removes_it_from_list(auth_client: TestClient, card_id: int) -> None:
    """削除した会話記録が一覧に出てこなくなること。"""
    kept = _add(auth_client, card_id, event_name="残す")
    deleted = _add(auth_client, card_id, event_name="消す")

    auth_client.delete(f"/conversations/{deleted['id']}")

    names = [c["event_name"] for c in auth_client.get(f"/cards/{card_id}/conversations").json()]
    assert names == ["残す"]
    assert kept["id"] != deleted["id"]


def test_delete_conversation_keeps_the_card(auth_client: TestClient, card_id: int) -> None:
    """会話記録を消しても名刺は残ること。

    消えるのは子だけで、親には影響しない（逆向きの CASCADE は無い）。
    """
    created = _add(auth_client, card_id)

    auth_client.delete(f"/conversations/{created['id']}")

    assert auth_client.get(f"/cards/{card_id}").status_code == 200


def test_delete_conversation_twice_returns_404(auth_client: TestClient, card_id: int) -> None:
    """同じ会話記録を 2 回削除すると、2 回目は 404 になること。"""
    created = _add(auth_client, card_id)

    assert auth_client.delete(f"/conversations/{created['id']}").status_code == 204
    assert auth_client.delete(f"/conversations/{created['id']}").status_code == 404


def test_deleting_a_card_keeps_its_conversations(auth_client: TestClient, card_id: int) -> None:
    """名刺を削除しても、その会話記録は残ること（#67。PART-12・PART-31）。

    #67 より前は、名刺の削除で会話記録も消えていた（CONV-05 の ON DELETE CASCADE）。
    複数人の会話を扱えるようにしたので、消えるのは参加関係だけにした。
    参加者がこの名刺だけの会話があると、確認なしの削除は 409 で止まる。
    """
    created = _add(auth_client, card_id)

    refused = auth_client.delete(f"/cards/{card_id}")

    assert refused.status_code == 409, refused.text
    assert refused.json()["conversation_ids"] == [created["id"]]

    # 確認したうえで削除すると、名刺は消えて会話記録は残る
    assert auth_client.delete(f"/cards/{card_id}?keep_unassigned=true").status_code == 204
    assert auth_client.get(f"/cards/{card_id}").status_code == 404
    assert auth_client.patch(f"/conversations/{created['id']}", json={}).status_code == 200


# ================================================================ ログインと持ち主


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/cards/1/conversations"),
        ("GET", "/cards/1/conversations"),
        ("GET", "/conversations/1"),
        ("PATCH", "/conversations/1"),
        ("DELETE", "/conversations/1"),
    ],
)
def test_requires_login(client: TestClient, method: str, path: str) -> None:
    """未ログインではすべて 401 になること。

    client（auth_client ではない）を使うと Authorization ヘッダーが付かない。
    """
    response = client.request(method, path, json={"met_at": MET_AT})

    assert response.status_code == 401


def test_cannot_add_conversation_to_another_users_card(
    auth_client: TestClient, other: LoggedInUser, card_id: int
) -> None:
    """他のユーザーの名刺に会話記録を追加できないこと。

    403 ではなく 404 にするのは、「その id の名刺は存在する」ことを
    知らせないため（CARD-47 と同じ考え方）。
    """
    response = auth_client.post(
        f"/cards/{card_id}/conversations",
        json={"met_at": MET_AT},
        headers=other.headers,
    )

    assert response.status_code == 404


def test_cannot_list_another_users_conversations(
    auth_client: TestClient, other: LoggedInUser, card_id: int
) -> None:
    """他のユーザーの名刺の会話記録を一覧できないこと。"""
    _add(auth_client, card_id, event_name="◯◯展示会")

    response = auth_client.get(f"/cards/{card_id}/conversations", headers=other.headers)

    assert response.status_code == 404


def test_cannot_update_another_users_conversation(
    auth_client: TestClient, other: LoggedInUser, card_id: int
) -> None:
    """他のユーザーの会話記録を編集できないこと。

    会話記録は持ち主を持たないため、名刺をたどって確かめている
    （crud 側で cards と JOIN している）。
    """
    created = _add(auth_client, card_id)

    response = auth_client.patch(
        f"/conversations/{created['id']}",
        json={"summary": "書き換え"},
        headers=other.headers,
    )

    assert response.status_code == 404
    # 元の内容が変わっていないこと
    assert auth_client.get(f"/cards/{card_id}/conversations").json()[0]["summary"] is None


def test_cannot_delete_another_users_conversation(
    auth_client: TestClient, other: LoggedInUser, card_id: int
) -> None:
    """他のユーザーの会話記録を削除できないこと。"""
    created = _add(auth_client, card_id)

    response = auth_client.delete(f"/conversations/{created['id']}", headers=other.headers)

    assert response.status_code == 404
    # 消えていないこと
    assert len(auth_client.get(f"/cards/{card_id}/conversations").json()) == 1


# ================================================================ OpenAPI


def test_openapi_contains_conversation_endpoints(auth_client: TestClient) -> None:
    """OpenAPI 仕様に 4 本が載っていること（フロントの型生成の前提）。"""
    schema = auth_client.get("/openapi.json").json()

    nested = schema["paths"]["/cards/{card_id}/conversations"]
    assert "201" in nested["post"]["responses"]
    assert "404" in nested["post"]["responses"]
    list_schema = nested["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert list_schema["type"] == "array"
    # 一覧は文字起こしを含まない形
    assert list_schema["items"]["$ref"].endswith("/ConversationSummaryRead")

    flat = schema["paths"]["/conversations/{conversation_id}"]
    # 1 件取得は文字起こしつきの形
    detail_schema = flat["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert detail_schema["$ref"].endswith("/ConversationRead")
    assert "404" in flat["get"]["responses"]
    assert flat["patch"]["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "/ConversationUpdate"
    )
    assert "404" in flat["patch"]["responses"]
    assert "204" in flat["delete"]["responses"]
    assert "content" not in flat["delete"]["responses"]["204"]

    # 入力に card_id が無いこと（URL で決まるため）
    assert "card_id" not in schema["components"]["schemas"]["ConversationCreate"]["properties"]
    assert "card_id" not in schema["components"]["schemas"]["ConversationUpdate"]["properties"]
    # 出力には含まれること（PATCH / DELETE を呼ぶ側が親を知るため）
    assert "card_id" in schema["components"]["schemas"]["ConversationRead"]["properties"]
    assert "card_id" in schema["components"]["schemas"]["ConversationSummaryRead"]["properties"]

    # 文字起こしは「全文つきの形」にだけあること
    assert "transcript" in schema["components"]["schemas"]["ConversationRead"]["properties"]
    summary_props = schema["components"]["schemas"]["ConversationSummaryRead"]["properties"]
    assert "transcript" not in summary_props
    assert "summary" in summary_props  # 要約は一覧でも読むので含まれる
