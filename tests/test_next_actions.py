"""次のアクション（Issue #73）のテスト。

仕様書 docs/specs/next-actions.md §4 に対応する。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import event, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.crud import next_action as crud_next_action
from app.models.next_action import NextAction
from app.schemas.next_action import NextActionUpdate
from tests.auth_helpers import log_in_new_user

MET_AT = "2026-12-15T10:30:00+09:00"


def _key() -> dict[str, str]:
    return {"Idempotency-Key": str(uuid4())}


def _switch_to_new_user(client: TestClient, email: str) -> None:
    """新しいユーザーでログインし、以降の呼び出しをそのユーザーとして行う。"""
    client.headers.update(log_in_new_user(client, email).headers)


def _create_conversation(client: TestClient, met_at: str = MET_AT, name: str = "山田太郎") -> int:
    card = client.post("/cards", json={"name": name})
    assert card.status_code == 201, card.text
    created = client.post(
        f"/cards/{card.json()['id']}/conversations",
        json={"met_at": met_at, "event_name": "展示会A"},
    )
    assert created.status_code == 201, created.text
    conversation_id: int = created.json()["id"]
    return conversation_id


def _add(client: TestClient, conversation_id: int, **body: Any) -> dict[str, Any]:
    response = client.post(
        f"/conversations/{conversation_id}/next-actions",
        json={"content": "資料を送る", **body},
        headers=_key(),
    )
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


def _patch(client: TestClient, action_id: int, **body: Any) -> dict[str, Any]:
    response = client.patch(f"/next-actions/{action_id}", json=body)
    assert response.status_code == 200, response.text
    updated: dict[str, Any] = response.json()
    return updated


def _listed(client: TestClient, **params: str | int) -> list[dict[str, Any]]:
    response = client.get("/next-actions", params=params)
    assert response.status_code == 200, response.text
    body: list[dict[str, Any]] = response.json()
    return body


def _contents(items: list[dict[str, Any]]) -> list[str]:
    return [item["content"] for item in items]


def _of_conversation(client: TestClient, conversation_id: int) -> list[dict[str, Any]]:
    response = client.get(f"/conversations/{conversation_id}/next-actions")
    assert response.status_code == 200, response.text
    body: list[dict[str, Any]] = response.json()
    return body


# ================================================================ 登録


def test_create_returns_open_action_and_lists_it(auth_client: TestClient) -> None:
    """登録すると 201 で未完了・期限つきで返り、会話ごとの一覧に出る（NACT-06、T-01）。"""
    conversation_id = _create_conversation(auth_client)

    created = _add(
        auth_client, conversation_id, content="金曜までに資料を送る", due_date="2026-12-25"
    )

    assert set(created) == {
        "id",
        "conversation_id",
        "content",
        "due_date",
        "completed",
        "completed_at",
        "created_at",
        "updated_at",
    }
    assert created["conversation_id"] == conversation_id
    assert created["content"] == "金曜までに資料を送る"
    assert created["due_date"] == "2026-12-25"
    assert created["completed"] is False
    assert created["completed_at"] is None
    assert [item["id"] for item in _of_conversation(auth_client, conversation_id)] == [
        created["id"]
    ]


def test_due_date_is_optional(auth_client: TestClient) -> None:
    """期限は省略でき、null で返る（NACT-04、T-02）。"""
    conversation_id = _create_conversation(auth_client)

    assert _add(auth_client, conversation_id)["due_date"] is None
    assert _add(auth_client, conversation_id, due_date=None)["due_date"] is None


def test_content_is_validated(auth_client: TestClient) -> None:
    """content は前後の空白を除いて 1〜200 文字。定義に無い項目は 422（NACT-05、T-03）。"""
    conversation_id = _create_conversation(auth_client)
    url = f"/conversations/{conversation_id}/next-actions"

    for content in ("", "   ", "あ" * 201):
        response = auth_client.post(url, json={"content": content}, headers=_key())
        assert response.status_code == 422, repr(content)
    extra = auth_client.post(url, json={"content": "送る", "owner_id": 1}, headers=_key())
    assert extra.status_code == 422

    assert _add(auth_client, conversation_id, content="  送る　")["content"] == "送る"
    assert _add(auth_client, conversation_id, content="あ" * 200)["content"] == "あ" * 200


def test_idempotency_key_is_required_and_dedupes(auth_client: TestClient) -> None:
    """Idempotency-Key が無ければ 422。同じキーで送り直しても 1 件のまま（NACT-07、T-04）。"""
    conversation_id = _create_conversation(auth_client)
    url = f"/conversations/{conversation_id}/next-actions"

    missing = auth_client.post(url, json={"content": "送る"})
    assert missing.status_code == 422

    headers = _key()
    first = auth_client.post(url, json={"content": "送る"}, headers=headers)
    again = auth_client.post(url, json={"content": "送る"}, headers=headers)

    assert first.status_code == 201
    assert again.status_code == 201
    assert again.json()["id"] == first.json()["id"]
    assert len(_of_conversation(auth_client, conversation_id)) == 1


def test_other_users_conversation_is_404(client: TestClient) -> None:
    """他のユーザーの会話への登録・一覧は 404（NACT-03、T-05）。"""
    _switch_to_new_user(client, "owner-actions@example.com")
    conversation_id = _create_conversation(client)

    _switch_to_new_user(client, "intruder-actions@example.com")
    url = f"/conversations/{conversation_id}/next-actions"
    created = client.post(url, json={"content": "送る"}, headers=_key())
    listed = client.get(url)

    assert created.status_code == 404
    assert created.json() == {"detail": f"会話記録が見つかりません (id={conversation_id})"}
    assert listed.status_code == 404


# ================================================================ 完了


def test_completing_moves_action_to_completed_list(auth_client: TestClient) -> None:
    """完了にすると未完了の一覧から消え、完了済みに出る。再取得しても戻らない（T-06）。"""
    conversation_id = _create_conversation(auth_client)
    done = _add(auth_client, conversation_id, content="資料を送る")
    _add(auth_client, conversation_id, content="見積もりを出す")

    updated = _patch(auth_client, done["id"], completed=True)

    assert updated["completed"] is True
    assert updated["completed_at"] is not None
    assert _contents(_listed(auth_client)) == ["見積もりを出す"]
    assert _contents(_listed(auth_client, status="open")) == ["見積もりを出す"]
    assert _contents(_listed(auth_client, status="completed")) == ["資料を送る"]


def test_completing_twice_keeps_first_time_and_reopen_clears(auth_client: TestClient) -> None:
    """完了済みをもう一度完了にしても completed_at は変わらず、戻すと NULL（NACT-13、T-07）。"""
    action = _add(auth_client, _create_conversation(auth_client))
    first = _patch(auth_client, action["id"], completed=True)

    again = _patch(auth_client, action["id"], completed=True)
    reopened = _patch(auth_client, action["id"], completed=False)

    assert again["completed_at"] == first["completed_at"]
    assert reopened["completed"] is False
    assert reopened["completed_at"] is None
    assert _contents(_listed(auth_client)) == ["資料を送る"]


def test_patch_distinguishes_null_from_omitted(auth_client: TestClient) -> None:
    """due_date の null は期限を外し、省略は変えない。content の null は 422（NACT-12、T-08）。"""
    action = _add(auth_client, _create_conversation(auth_client), due_date="2026-12-25")

    renamed = _patch(auth_client, action["id"], content="資料を郵送する")
    assert renamed["due_date"] == "2026-12-25", "省略した due_date は変わらない"
    assert renamed["content"] == "資料を郵送する"

    cleared = _patch(auth_client, action["id"], due_date=None)
    assert cleared["due_date"] is None

    for body in ({"content": None}, {"completed": None}, {"content": "  "}, {"owner_id": 2}):
        response = auth_client.patch(f"/next-actions/{action['id']}", json=body)
        assert response.status_code == 422, body


# ================================================================ 会話をまたいだ一覧


def test_list_order(auth_client: TestClient) -> None:
    """未完了は期限の早い順（期限なしは最後）、完了済みは完了の新しい順（NACT-10、T-09）。"""
    conversation_id = _create_conversation(auth_client)
    no_due = _add(auth_client, conversation_id, content="期限なし")
    later = _add(auth_client, conversation_id, content="12/28", due_date="2026-12-28")
    sooner = _add(auth_client, conversation_id, content="12/22", due_date="2026-12-22")
    same_day = _add(auth_client, conversation_id, content="12/22 その2", due_date="2026-12-22")
    del no_due, later

    assert _contents(_listed(auth_client)) == ["12/22", "12/22 その2", "12/28", "期限なし"]

    _patch(auth_client, same_day["id"], completed=True)
    _patch(auth_client, sooner["id"], completed=True)
    assert _contents(_listed(auth_client, status="completed")) == ["12/22", "12/22 その2"]


def test_list_item_points_back_to_conversation(auth_client: TestClient) -> None:
    """一覧の 1 件に元の会話の ID・会った日時・参加者の名刺 ID が入る（NACT-09、T-10）。"""
    conversation_id = _create_conversation(auth_client)
    participant = auth_client.get(f"/conversations/{conversation_id}").json()
    _add(auth_client, conversation_id)

    [item] = _listed(auth_client)

    assert item["conversation_id"] == conversation_id
    assert item["conversation"] == {
        "id": conversation_id,
        "met_at": participant["met_at"],
        "event_name": "展示会A",
        "participant_card_ids": participant["participant_card_ids"],
    }
    assert auth_client.get(f"/conversations/{item['conversation']['id']}").status_code == 200


def test_other_users_actions_are_invisible(client: TestClient) -> None:
    """他のユーザーのアクションは一覧に出ず、編集・削除は 404（NACT-03、T-11）。"""
    _switch_to_new_user(client, "owner2-actions@example.com")
    action = _add(client, _create_conversation(client))

    _switch_to_new_user(client, "intruder2-actions@example.com")
    assert _listed(client) == []
    assert _listed(client, status="completed") == []
    patched = client.patch(f"/next-actions/{action['id']}", json={"completed": True})
    deleted = client.delete(f"/next-actions/{action['id']}")
    expected = {"detail": f"次のアクションが見つかりません (id={action['id']})"}
    assert (patched.status_code, patched.json()) == (404, expected)
    assert (deleted.status_code, deleted.json()) == (404, expected)
    assert client.patch("/next-actions/999999", json={"completed": True}).status_code == 404


def test_delete_returns_204(auth_client: TestClient) -> None:
    """削除すると 204 で、一覧から消える（NACT-15、T-12）。"""
    conversation_id = _create_conversation(auth_client)
    action = _add(auth_client, conversation_id)

    response = auth_client.delete(f"/next-actions/{action['id']}")

    assert response.status_code == 204
    assert response.content == b""
    assert _listed(auth_client) == []
    assert _of_conversation(auth_client, conversation_id) == []


def test_deleting_conversation_deletes_actions(auth_client: TestClient) -> None:
    """会話記録を消すと、そのアクションも消える（NACT-02、T-13）。"""
    removed = _create_conversation(auth_client)
    kept = _create_conversation(auth_client, name="佐藤花子")
    _add(auth_client, removed, content="消える")
    _add(auth_client, kept, content="残る")

    assert auth_client.delete(f"/conversations/{removed}").status_code == 204

    assert _contents(_listed(auth_client)) == ["残る"]


def test_status_and_pagination(auth_client: TestClient) -> None:
    """status が不正なら 422。limit・offset で区切れる（NACT-09、T-14）。"""
    conversation_id = _create_conversation(auth_client)
    for day in range(21, 26):
        _add(auth_client, conversation_id, content=f"12/{day}", due_date=f"2026-12-{day}")

    assert auth_client.get("/next-actions", params={"status": "all"}).status_code == 422
    assert auth_client.get("/next-actions", params={"limit": 0}).status_code == 422
    assert auth_client.get("/next-actions", params={"limit": 101}).status_code == 422
    assert _contents(_listed(auth_client, limit=2)) == ["12/21", "12/22"]
    assert _contents(_listed(auth_client, limit=2, offset=2)) == ["12/23", "12/24"]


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


def _list_selects(client: TestClient, count: int) -> int:
    for index in range(count):
        _add(client, _create_conversation(client, name=f"相手 {index}"))
    with _count_selects() as statements:
        assert len(_listed(client)) == count
    return len(statements)


def test_list_select_count_is_constant(client: TestClient) -> None:
    """アクションが 1 件でも 5 件でも、一覧の SELECT の本数が同じ（NACT-11、T-15）。"""
    _switch_to_new_user(client, "one-actions@example.com")
    one = _list_selects(client, 1)
    _switch_to_new_user(client, "five-actions@example.com")
    five = _list_selects(client, 5)

    assert one == five


def test_conversation_list_order(auth_client: TestClient) -> None:
    """会話ごとの一覧は、未完了（期限順）→ 完了済み（新しい順）の順（NACT-08、T-16）。"""
    conversation_id = _create_conversation(auth_client)
    first_done = _add(auth_client, conversation_id, content="先に完了", due_date="2026-12-20")
    _add(auth_client, conversation_id, content="期限なし")
    _add(auth_client, conversation_id, content="12/30", due_date="2026-12-30")
    later_done = _add(auth_client, conversation_id, content="後で完了")
    _patch(auth_client, first_done["id"], completed=True)
    _patch(auth_client, later_done["id"], completed=True)

    assert _contents(_of_conversation(auth_client, conversation_id)) == [
        "12/30",
        "期限なし",
        "後で完了",
        "先に完了",
    ]


# ================================================================ レビューで足したもの


def test_concurrent_complete_keeps_the_first_time(
    auth_client: TestClient, db_session: Session
) -> None:
    """読んだあとに別のリクエストが完了にしていても、その日時を上書きしない（NACT-13、T-17）。

    二度押しで 2 つの PATCH がほぼ同時に届くと、どちらも「未完了」を読む。
    後から書く側が「今」で上書きすると、最初に完了にした日時が消える。
    ここでは、ORM が読んだあとに SQL で完了にして、その状況を作る。
    """
    action_id = _add(auth_client, _create_conversation(auth_client))["id"]
    action = db_session.get(NextAction, action_id)
    assert action is not None
    assert action.completed_at is None
    first = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
    # synchronize_session=False: 手元のオブジェクトは「未完了」のまま（読んだあとに
    # 別のリクエストが書いた状況）にする
    db_session.execute(
        update(NextAction)
        .where(NextAction.id == action_id)
        .values(completed_at=first)
        .execution_options(synchronize_session=False)
    )
    assert action.completed_at is None

    updated = crud_next_action.update_next_action(
        db_session, action, NextActionUpdate(completed=True)
    )

    assert updated.completed_at == first


def test_completed_ties_are_ordered_by_id(auth_client: TestClient, db_session: Session) -> None:
    """会話ごとの一覧で、完了の日時が同じものは id の昇順（期限によらない。NACT-08、T-18）。"""
    conversation_id = _create_conversation(auth_client)
    first = _add(
        auth_client, conversation_id, content="先に登録（期限が遅い）", due_date="2026-12-30"
    )
    second = _add(
        auth_client, conversation_id, content="後に登録（期限が早い）", due_date="2026-12-01"
    )
    same = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
    db_session.execute(
        update(NextAction)
        .where(NextAction.id.in_([first["id"], second["id"]]))
        .values(completed_at=same)
    )
    db_session.expire_all()

    assert _contents(_of_conversation(auth_client, conversation_id)) == [
        "先に登録（期限が遅い）",
        "後に登録（期限が早い）",
    ]


def test_completed_must_be_a_real_boolean(auth_client: TestClient) -> None:
    """completed に文字列（"yes" など）を送ると 422（NACT-12、T-19）。"""
    action = _add(auth_client, _create_conversation(auth_client))

    for value in ("yes", "true", 1, "1"):
        response = auth_client.patch(f"/next-actions/{action['id']}", json={"completed": value})
        assert response.status_code == 422, value
    assert _listed(auth_client)[0]["completed"] is False


def test_idempotency_key_mismatch_and_replay_after_delete(auth_client: TestClient) -> None:
    """同じキーを別の会話に使うと 409、消したあとの再送は 404（NACT-07、T-20）。

    IDEM-11（パスも照合に使う）と IDEM-17（作ったものが無ければ 404）を、この API で確かめる。
    """
    first = _create_conversation(auth_client)
    other = _create_conversation(auth_client, name="佐藤花子")
    headers = _key()
    created = auth_client.post(
        f"/conversations/{first}/next-actions", json={"content": "送る"}, headers=headers
    )
    assert created.status_code == 201

    elsewhere = auth_client.post(
        f"/conversations/{other}/next-actions", json={"content": "送る"}, headers=headers
    )
    assert elsewhere.status_code == 409
    assert elsewhere.json()["code"] == "key_mismatch"

    assert auth_client.delete(f"/next-actions/{created.json()['id']}").status_code == 204
    replay = auth_client.post(
        f"/conversations/{first}/next-actions", json={"content": "送る"}, headers=headers
    )
    assert replay.status_code == 404


def test_list_does_not_load_transcripts(auth_client: TestClient) -> None:
    """会話をまたいだ一覧の SQL に、文字起こしの列を含めない（NACT-11、T-21）。"""
    _add(auth_client, _create_conversation(auth_client))

    with _count_selects() as statements:
        _listed(auth_client)

    assert statements
    assert not any("transcript" in statement for statement in statements)
