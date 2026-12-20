"""名刺 1 枚の所属を変える（PATCH /cards/{card_id}/person）のテスト。

仕様書 docs/specs/people.md の PSN-28〜PSN-40 に対応する。
Issue #66 の完了条件「同じ人物の名刺をまとめられる」「まとめを解除できる」を確認する。

用語:
    まとめる（join）… person_id に他の人物の ID を送り、その人物へ移す
    解除する（split）… person_id に null を送り、新しい人物へ移す
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import Engine

from tests.auth_helpers import LoggedInUser, log_in_new_user


@contextmanager
def count_selects() -> Iterator[list[str]]:
    """この中で実行された SELECT 文を集める（tests/test_cards_last_met.py と同じ仕組み）。"""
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


@pytest.fixture
def other(client: TestClient) -> LoggedInUser:
    return log_in_new_user(client, "other@example.com")


def _create_card(client: TestClient, name: str, **fields: Any) -> dict[str, Any]:
    response = client.post("/cards", json={"name": name, **fields})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def _move(client: TestClient, card_id: int, *, expected: int, to: int | None) -> Any:
    return client.patch(
        f"/cards/{card_id}/person",
        json={"expected_person_id": expected, "person_id": to},
    )


def _person_id_of(client: TestClient, card_id: int) -> int:
    response = client.get(f"/cards/{card_id}")
    assert response.status_code == 200, response.text
    person_id: int = response.json()["person_id"]
    return person_id


# ================================================================ まとめる（PSN-29・PSN-37）


def test_join_moves_one_card_to_the_person(auth_client: TestClient) -> None:
    """PSN-29・PSN-37: 名刺 1 枚だけが移り、名刺 ID・会話記録・メモ・タグは変わらない。"""
    keep = _create_card(auth_client, "見本太郎（現職）")
    moved = _create_card(auth_client, "見本太郎（前職）")
    auth_client.post(
        f"/cards/{moved['id']}/conversations", json={"met_at": "2026-12-08T10:00:00+09:00"}
    )
    auth_client.post(f"/cards/{moved['id']}/notes", json={"body": "前職のときのメモ"})
    auth_client.post(f"/cards/{moved['id']}/tags", json={"name": "展示会A"})

    response = _move(auth_client, moved["id"], expected=moved["person_id"], to=keep["person_id"])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == moved["id"]  # 名刺 ID は変わらない
    assert body["person_id"] == keep["person_id"]

    # 会話記録・メモ・タグ・氏名はそのまま残る（複製もされない）
    detail = auth_client.get(f"/cards/{moved['id']}").json()
    assert detail["name"] == "見本太郎（前職）"
    assert len(detail["conversations"]) == 1
    assert [note["body"] for note in detail["notes"]] == ["前職のときのメモ"]
    assert [tag["name"] for tag in detail["tags"]] == ["展示会A"]

    # 人物の履歴から 2 枚とも読める
    person = auth_client.get(f"/people/{keep['person_id']}").json()
    assert {card["id"] for card in person["cards"]} == {keep["id"], moved["id"]}


def test_join_leaves_the_other_cards_alone(auth_client: TestClient) -> None:
    """3 枚のうち 1 枚だけ動かしても、残り 2 枚の所属・会話記録・メモ・タグが変わらない。

    1 回の操作で動くのは名刺 1 枚だけ（PSN-04）。まとめ直しのたびに
    他の名刺の中身が書き換わると、取り返しがつかない。
    """
    first = _create_card(auth_client, "1 枚目")
    second = _create_card(auth_client, "2 枚目")
    third = _create_card(auth_client, "3 枚目")
    person_id = first["person_id"]
    _move(auth_client, second["id"], expected=second["person_id"], to=person_id)
    _move(auth_client, third["id"], expected=third["person_id"], to=person_id)
    auth_client.post(
        f"/cards/{first['id']}/conversations", json={"met_at": "2026-12-08T10:00:00+09:00"}
    )
    auth_client.post(f"/cards/{first['id']}/notes", json={"body": "1 枚目のメモ"})
    auth_client.post(f"/cards/{first['id']}/tags", json={"name": "展示会A"})
    auth_client.post(f"/cards/{third['id']}/tags", json={"name": "展示会B"})

    # 2 枚目だけを新しい人物へ外す
    split = _move(auth_client, second["id"], expected=person_id, to=None)

    assert split.status_code == 200, split.text
    assert split.json()["person_id"] != person_id

    assert _person_id_of(auth_client, first["id"]) == person_id
    assert _person_id_of(auth_client, third["id"]) == person_id
    first_detail = auth_client.get(f"/cards/{first['id']}").json()
    assert len(first_detail["conversations"]) == 1
    assert [note["body"] for note in first_detail["notes"]] == ["1 枚目のメモ"]
    assert [tag["name"] for tag in first_detail["tags"]] == ["展示会A"]
    third_detail = auth_client.get(f"/cards/{third['id']}").json()
    assert [tag["name"] for tag in third_detail["tags"]] == ["展示会B"]


# ================================================================ 解除する（PSN-33・PSN-34）


def test_split_issues_a_new_person(auth_client: TestClient) -> None:
    """PSN-34: person_id に null を送ると、その名刺だけが新しい人物になる。"""
    keep = _create_card(auth_client, "残る名刺")
    moved = _create_card(auth_client, "外す名刺")
    person_id = keep["person_id"]
    _move(auth_client, moved["id"], expected=moved["person_id"], to=person_id)

    response = _move(auth_client, moved["id"], expected=person_id, to=None)

    assert response.status_code == 200, response.text
    new_person_id = response.json()["person_id"]
    assert new_person_id != person_id
    assert new_person_id != moved["person_id"]  # 元の人物は消えており、再利用もしない
    assert [card["id"] for card in auth_client.get(f"/people/{new_person_id}").json()["cards"]] == [
        moved["id"]
    ]
    assert [card["id"] for card in auth_client.get(f"/people/{person_id}").json()["cards"]] == [
        keep["id"]
    ]


def test_split_of_a_single_card_person_changes_nothing(auth_client: TestClient) -> None:
    """PSN-33: 名刺 1 枚だけの人物の解除は、人物を増やさず 200 を返す。

    新しい人物を作ると、「解除」を押すたびに人物の ID が変わってしまう。
    """
    card = _create_card(auth_client, "見本太郎")

    response = _move(auth_client, card["id"], expected=card["person_id"], to=None)

    assert response.status_code == 200, response.text
    assert response.json()["person_id"] == card["person_id"]


def test_join_to_the_same_person_changes_nothing(auth_client: TestClient) -> None:
    """PSN-32: 今の所属と同じ人物を指定しても、何も変えずに 200 を返す。"""
    card = _create_card(auth_client, "見本太郎")

    response = _move(auth_client, card["id"], expected=card["person_id"], to=card["person_id"])

    assert response.status_code == 200, response.text
    assert response.json()["person_id"] == card["person_id"]


def test_emptied_person_is_gone_and_its_id_is_not_reused(auth_client: TestClient) -> None:
    """PSN-35・PSN-07: 空になった人物は 404 になり、その ID は別人に振り直されない。"""
    keep = _create_card(auth_client, "残る名刺")
    moved = _create_card(auth_client, "移す名刺")
    emptied_person_id = moved["person_id"]

    _move(auth_client, moved["id"], expected=emptied_person_id, to=keep["person_id"])

    gone = auth_client.get(f"/people/{emptied_person_id}")
    assert gone.status_code == 404
    assert gone.json() == {"detail": f"人物が見つかりません (id={emptied_person_id})"}

    # 空いた ID が次の人物に使い回されない（古い ID で他人の履歴が読めてしまうため）
    later = _create_card(auth_client, "あとから登録した名刺")
    assert later["person_id"] != emptied_person_id


# ================================================================ 同時操作（PSN-31）


def test_stale_expected_person_id_returns_409(auth_client: TestClient) -> None:
    """PSN-31: 古い expected_person_id での変更は 409 にし、先に入った変更を保持する。

    2 台の端末で同じ名刺を開いている状況:
        端末 A がまとめたあと、画面を更新していない端末 B が
        「自分が見ていた所属」を前提に別の人物へ移そうとする。
        そのまま通すと、端末 A の操作が黙って取り消される。
    """
    first = _create_card(auth_client, "1 枚目")
    second = _create_card(auth_client, "2 枚目")
    third = _create_card(auth_client, "3 枚目")
    stale_person_id = second["person_id"]

    assert (
        _move(
            auth_client, second["id"], expected=stale_person_id, to=first["person_id"]
        ).status_code
        == 200
    )

    response = _move(auth_client, second["id"], expected=stale_person_id, to=third["person_id"])

    assert response.status_code == 409
    assert response.json() == {"detail": "名刺の所属が変更されています"}
    # 先に入った変更がそのまま残っている（上書きされていない）
    assert _person_id_of(auth_client, second["id"]) == first["person_id"]


# ================================================================ 他のユーザー（PSN-38）


def test_other_users_person_as_target_returns_404(
    auth_client: TestClient, client: TestClient, other: LoggedInUser
) -> None:
    """PSN-38: 他のユーザーの人物を追加先にしても 404 で、所属は変わらない。"""
    mine = _create_card(auth_client, "自分の名刺")
    theirs = client.post("/cards", json={"name": "他人の名刺"}, headers=other.headers).json()

    response = _move(auth_client, mine["id"], expected=mine["person_id"], to=theirs["person_id"])

    assert response.status_code == 404
    assert response.json() == {"detail": f"人物が見つかりません (id={theirs['person_id']})"}
    assert _person_id_of(auth_client, mine["id"]) == mine["person_id"]
    # 他人の名刺の所属も変わっていない
    their_detail = client.get(f"/cards/{theirs['id']}", headers=other.headers).json()
    assert their_detail["person_id"] == theirs["person_id"]


def test_other_users_card_returns_404(
    auth_client: TestClient, client: TestClient, other: LoggedInUser
) -> None:
    """PSN-38: 他のユーザーの名刺は、存在しない名刺と同じ 404 にする。"""
    mine = _create_card(auth_client, "自分の名刺")
    theirs = client.post("/cards", json={"name": "他人の名刺"}, headers=other.headers).json()

    response = _move(auth_client, theirs["id"], expected=theirs["person_id"], to=mine["person_id"])

    assert response.status_code == 404
    assert response.json() == {"detail": f"名刺が見つかりません (id={theirs['id']})"}
    their_detail = client.get(f"/cards/{theirs['id']}", headers=other.headers).json()
    assert their_detail["person_id"] == theirs["person_id"]


def test_unknown_target_person_returns_404(auth_client: TestClient) -> None:
    """PSN-30 の 2 番目: 追加先の人物が存在しなければ 404。"""
    card = _create_card(auth_client, "見本太郎")

    response = _move(auth_client, card["id"], expected=card["person_id"], to=999999)

    assert response.status_code == 404
    assert response.json() == {"detail": "人物が見つかりません (id=999999)"}
    assert _person_id_of(auth_client, card["id"]) == card["person_id"]


# ================================================================ 入力の検証（PSN-28・PSN-40）


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"person_id": 1}, id="expected_person_id を省略"),
        pytest.param({"expected_person_id": 1}, id="person_id を省略"),
        pytest.param({}, id="どちらも省略"),
        pytest.param({"expected_person_id": 0, "person_id": 1}, id="expected が 0"),
        pytest.param({"expected_person_id": 1, "person_id": 0}, id="person_id が 0"),
        pytest.param({"expected_person_id": -1, "person_id": 1}, id="expected が負数"),
        pytest.param({"expected_person_id": 1, "person_id": -1}, id="person_id が負数"),
        pytest.param({"expected_person_id": "1", "person_id": 1}, id="expected が文字列"),
        pytest.param({"expected_person_id": 1, "person_id": "1"}, id="person_id が文字列"),
        pytest.param({"expected_person_id": None, "person_id": 1}, id="expected が null"),
        pytest.param({"expected_person_id": 1, "person_id": 1, "x": 1}, id="定義にない項目"),
    ],
)
def test_invalid_payload_returns_422(auth_client: TestClient, payload: dict[str, Any]) -> None:
    """PSN-28: 省略・0・負数・整数でない値・定義にない項目は 422。

    person_id の null だけは正しい入力（まとめの解除）なので、ここには入れない。
    """
    card = _create_card(auth_client, "見本太郎")

    response = auth_client.patch(f"/cards/{card['id']}/person", json=payload)

    assert response.status_code == 422, response.text
    assert _person_id_of(auth_client, card["id"]) == card["person_id"]


def test_missing_card_returns_404_even_with_invalid_payload(auth_client: TestClient) -> None:
    """PSN-40: 名刺の確認は本文の検証より先に行う（CARD-65 と同じ）。

    順番が逆だと、他人の名刺の ID に空の本文を送った人に 422 が返り、
    「本文さえ直せば通る名刺だ」と分かってしまう。
    """
    assert auth_client.patch("/cards/999999/person", json={}).status_code == 404


def test_requires_login(client: TestClient) -> None:
    """PSN-39: 未ログイン・不正なトークンでは 401。"""
    payload = {"expected_person_id": 1, "person_id": 2}

    unauthenticated = client.patch("/cards/1/person", json=payload)
    assert unauthenticated.status_code == 401
    assert unauthenticated.headers["www-authenticate"] == "Bearer"

    bad_token = client.patch(
        "/cards/1/person", json=payload, headers={"Authorization": "Bearer not-a-token"}
    )
    assert bad_token.status_code == 401


def test_patch_card_person_is_in_openapi(client: TestClient) -> None:
    """PSN-43: フロントの型生成の前提（本文と返る状態）を固定する。"""
    schema = client.get("/openapi.json").json()

    operation = schema["paths"]["/cards/{card_id}/person"]["patch"]
    assert operation["security"] == [{"OAuth2PasswordBearer": []}]
    assert "404" in operation["responses"]
    assert "409" in operation["responses"]

    body = schema["components"]["schemas"]["CardPersonUpdate"]
    assert set(body["required"]) == {"expected_person_id", "person_id"}
    assert body["additionalProperties"] is False


# ================================================================ 名刺の削除（PSN-42）


def test_deleting_the_last_card_deletes_the_person(auth_client: TestClient) -> None:
    """PSN-42: 最後の 1 枚を消すと人物も消え、その person_id は 404 になる。

    名刺 0 枚の人物を残すと、履歴の画面を開いても何も無い人物が
    一覧に並び続ける（PSN-06）。
    """
    card = _create_card(auth_client, "見本太郎")
    person_id = card["person_id"]

    assert auth_client.delete(f"/cards/{card['id']}").status_code == 204

    response = auth_client.get(f"/people/{person_id}")
    assert response.status_code == 404
    assert response.json() == {"detail": f"人物が見つかりません (id={person_id})"}


def test_deleting_one_of_several_cards_keeps_the_person(auth_client: TestClient) -> None:
    """PSN-42: 名刺が残る人物は消さない。残った名刺の所属も変わらない。"""
    keep = _create_card(auth_client, "残る名刺")
    removed = _create_card(auth_client, "消す名刺")
    person_id = keep["person_id"]
    _move(auth_client, removed["id"], expected=removed["person_id"], to=person_id)

    assert auth_client.delete(f"/cards/{removed['id']}").status_code == 204

    person = auth_client.get(f"/people/{person_id}")
    assert person.status_code == 200, person.text
    assert [card["id"] for card in person.json()["cards"]] == [keep["id"]]
    assert _person_id_of(auth_client, keep["id"]) == person_id


def test_the_card_row_is_locked_before_the_check(auth_client: TestClient) -> None:
    """PSN-36: 照合の前に名刺の行をロックする。

    SQL を見て確かめている理由:
        1 スレッドのテストクライアントでは「同時に 2 つ送る」状況を作れず、
        ロックの有無は振る舞いの差として現れない。ここだけは発行された
        SQL を見て、照合の前に行を押さえていることを確かめる。

    FOR UPDATE ではなく FOR NO KEY UPDATE である理由:
        FOR UPDATE はこの名刺に会話記録・メモ・タグを足す処理（外部キーの
        確かめで cards の行に FOR KEY SHARE をかける）とぶつかる。
        所属の変更どうしは FOR NO KEY UPDATE でもぶつかるので、照合には足りる。
    """
    keep = _create_card(auth_client, "残る名刺")
    moved = _create_card(auth_client, "移す名刺")

    with count_selects() as statements:
        response = _move(
            auth_client, moved["id"], expected=moved["person_id"], to=keep["person_id"]
        )

    assert response.status_code == 200, response.text
    locking = [sql for sql in statements if "FOR NO KEY UPDATE" in sql]
    assert len(locking) == 1, f"名刺の行をロックする SELECT が 1 本ではない: {statements}"
    assert "FROM cards" in locking[0]
    # 名刺の行は FOR UPDATE では押さえない（会話記録・メモ・タグの追加とぶつかるため）
    assert not [
        sql
        for sql in statements
        if "FROM cards" in sql and "FOR UPDATE" in sql and "NO KEY" not in sql
    ]


def test_the_people_rows_are_locked_before_counting(auth_client: TestClient) -> None:
    """PSN-36: 「人物に名刺が残っているか」を数える前に、人物の行もロックする。

    名刺の行だけをロックしても足りない理由:
        ロックされるのは「同じ名刺を同時に動かす」場合だけで、
        「同じ人物を、別々の名刺から同時に触る」場合は直列にならない。
        片方が「残り 0 枚」と数えている最中に、もう片方が名刺を入れてくると、
        入ってきた名刺が人物ごと巻き添えで消える
        （tests/test_card_person_concurrency.py で実際に起きることを確かめている）。

    SQL を見て確かめている理由は test_the_card_row_is_locked_before_the_check と同じ。
    """
    keep = _create_card(auth_client, "残る名刺")
    moved = _create_card(auth_client, "移す名刺")

    with count_selects() as statements:
        response = _move(
            auth_client, moved["id"], expected=moved["person_id"], to=keep["person_id"]
        )

    assert response.status_code == 200, response.text
    locked_before_counting = 0
    for sql in statements:
        if "count(*)" in sql and "FROM cards" in sql:
            break
        if "FROM people" in sql and "FOR UPDATE" in sql:
            locked_before_counting += 1
    else:  # pragma: no cover - 数えていないなら、この分岐自体が異常
        raise AssertionError(f"残りを数える SELECT が発行されていない: {statements}")

    # 移動元（残りを数える相手）と移動先（数えている間に消されないようにする相手）
    assert locked_before_counting >= 2, (
        f"残りを数える前に人物の行をロックしていない（{locked_before_counting} 本）: {statements}"
    )
