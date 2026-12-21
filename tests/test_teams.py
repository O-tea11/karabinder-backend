"""チームの API（Issue #74）のテスト。

仕様書 docs/specs/team-sharing.md §3・§6 に対応する。
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.crud import team as crud_team
from app.models.user import User
from tests.auth_helpers import LoggedInUser, log_in_new_user

MET_AT = "2026-12-15T10:30:00+09:00"


@pytest.fixture
def admin(client: TestClient) -> LoggedInUser:
    return log_in_new_user(client, "admin@example.com")


@pytest.fixture
def member(client: TestClient) -> LoggedInUser:
    return log_in_new_user(client, "member@example.com")


def _create_team(client: TestClient, user: LoggedInUser, name: str = "営業部") -> dict[str, Any]:
    response = client.post("/teams", json={"name": name}, headers=user.headers)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def _add_member(client: TestClient, admin: LoggedInUser, email: str) -> Any:
    return client.post("/teams/me/members", json={"email": email}, headers=admin.headers)


def _my_team(client: TestClient, user: LoggedInUser) -> Any:
    return client.get("/teams/me", headers=user.headers)


def _share_a_conversation(client: TestClient, user: LoggedInUser) -> int:
    card = client.post("/cards", json={"name": "山田太郎"}, headers=user.headers)
    assert card.status_code == 201, card.text
    created = client.post(
        f"/cards/{card.json()['id']}/conversations", json={"met_at": MET_AT}, headers=user.headers
    )
    assert created.status_code == 201, created.text
    conversation_id: int = created.json()["id"]
    shared = client.put(
        f"/conversations/{conversation_id}/sharing",
        json={"share_scope": "team", "recording_share_scope": "team"},
        headers=user.headers,
    )
    assert shared.status_code == 200, shared.text
    return conversation_id


def _sharing(client: TestClient, user: LoggedInUser, conversation_id: int) -> dict[str, str]:
    response = client.get(f"/conversations/{conversation_id}/sharing", headers=user.headers)
    assert response.status_code == 200, response.text
    body: dict[str, str] = response.json()
    return body


# ================================================================ 作る・見る


def test_create_team_makes_creator_admin(client: TestClient, admin: LoggedInUser) -> None:
    """チームを作ると 201 で、作った人が管理者として入る（TEAM-05、T-01）。"""
    body = _create_team(client, admin, name="  営業部　")

    assert body["name"] == "営業部"
    assert body["my_role"] == "admin"
    assert [(m["user_id"], m["email"], m["role"]) for m in body["members"]] == [
        (admin.id, "admin@example.com", "admin")
    ]
    assert _my_team(client, admin).json() == body


def test_create_team_conflict_and_validation(client: TestClient, admin: LoggedInUser) -> None:
    """もうチームに入っていれば 409。名前が空・101 文字は 422（TEAM-05、T-02）。"""
    for name in ("", "   ", "あ" * 101):
        response = client.post("/teams", json={"name": name}, headers=admin.headers)
        assert response.status_code == 422, repr(name)

    _create_team(client, admin)
    again = client.post("/teams", json={"name": "別のチーム"}, headers=admin.headers)

    assert again.status_code == 409
    assert again.json() == {"detail": "すでにチームに入っています"}


def test_my_team_is_404_without_team(client: TestClient, admin: LoggedInUser) -> None:
    """チームに入っていなければ /teams/me の操作は 404（TEAM-06、T-03）。"""
    expected = {"detail": "チームに入っていません"}

    assert (_my_team(client, admin).status_code, _my_team(client, admin).json()) == (404, expected)
    assert _add_member(client, admin, "x@example.com").status_code == 404
    assert client.delete("/teams/me", headers=admin.headers).status_code == 404


def test_requires_login(client: TestClient) -> None:
    """ログインしていなければ 401。"""
    assert client.post("/teams", json={"name": "営業部"}).status_code == 401
    assert client.get("/teams/me").status_code == 401


# ================================================================ メンバー


def test_admin_adds_member_by_email(
    client: TestClient, admin: LoggedInUser, member: LoggedInUser
) -> None:
    """加えると 201、もう一度で 200（1 人のまま）（TEAM-08、T-04）。

    大文字・前後の空白を含むアドレスでも見つかる。
    """
    _create_team(client, admin)

    first = _add_member(client, admin, " MEMBER@Example.com ")
    again = _add_member(client, admin, "member@example.com")

    assert first.status_code == 201, first.text
    assert first.json()["user_id"] == member.id
    assert first.json()["role"] == "member"
    assert again.status_code == 200
    team = _my_team(client, admin).json()
    assert [m["user_id"] for m in team["members"]] == [admin.id, member.id]
    member_view = _my_team(client, member).json()
    assert member_view["my_role"] == "member"
    assert member_view["id"] == team["id"]


def test_add_member_unknown_or_in_other_team(
    client: TestClient, admin: LoggedInUser, member: LoggedInUser
) -> None:
    """登録されていないアドレスは 404、別のチームの人は 409（TEAM-08、T-05）。"""
    _create_team(client, admin)
    _create_team(client, member, name="開発部")

    unknown = _add_member(client, admin, "nobody@example.com")
    other_team = _add_member(client, admin, "member@example.com")

    assert (unknown.status_code, unknown.json()) == (404, {"detail": "ユーザーが見つかりません"})
    assert other_team.status_code == 409
    assert other_team.json() == {"detail": "このユーザーは別のチームに入っています"}


def test_member_cannot_do_admin_operations(
    client: TestClient, admin: LoggedInUser, member: LoggedInUser
) -> None:
    """メンバーが加える・ほかの人を外す・チームを消すと 403（TEAM-07、TEAM-09、T-06）。"""
    log_in_new_user(client, "third@example.com")
    _create_team(client, admin)
    assert _add_member(client, admin, "member@example.com").status_code == 201
    expected = {"detail": "チームの管理者だけが行えます"}

    added = _add_member(client, member, "third@example.com")
    removed = client.delete(f"/teams/me/members/{admin.id}", headers=member.headers)
    deleted = client.delete("/teams/me", headers=member.headers)

    for response in (added, removed, deleted):
        assert (response.status_code, response.json()) == (403, expected)


def test_member_leaves_but_admin_cannot(
    client: TestClient, admin: LoggedInUser, member: LoggedInUser
) -> None:
    """メンバーは自分で抜けられる。管理者は自分を外せない（TEAM-09、T-07）。

    管理者が自分を外すと 409、もういない人を外すと 404。
    """
    _create_team(client, admin)
    _add_member(client, admin, "member@example.com")

    admin_self = client.delete(f"/teams/me/members/{admin.id}", headers=admin.headers)
    left = client.delete(f"/teams/me/members/{member.id}", headers=member.headers)
    missing = client.delete(f"/teams/me/members/{member.id}", headers=admin.headers)

    assert admin_self.status_code == 409
    assert admin_self.json() == {
        "detail": "管理者はチームを抜けられません（チームを削除してください）"
    }
    assert left.status_code == 204
    assert _my_team(client, member).status_code == 404
    assert (missing.status_code, missing.json()) == (404, {"detail": "メンバーが見つかりません"})


def test_delete_team(client: TestClient, admin: LoggedInUser, member: LoggedInUser) -> None:
    """チームを消すと、メンバーはどこにも入っていない状態になる（TEAM-10、T-08）。"""
    _create_team(client, admin)
    _add_member(client, admin, "member@example.com")

    assert client.delete("/teams/me", headers=admin.headers).status_code == 204

    assert _my_team(client, admin).status_code == 404
    assert _my_team(client, member).status_code == 404
    _create_team(client, member, name="作り直したチーム")


def test_leaving_resets_sharing_to_private(
    client: TestClient, admin: LoggedInUser, member: LoggedInUser
) -> None:
    """抜けた・外された・チームが消えた人の会話は、共有範囲が private に戻る（TEAM-11、T-09）。

    戻さないと、あとで別のチームに入ったときに、そのチームへ自動で見えてしまう。
    """
    third = log_in_new_user(client, "third@example.com")
    _create_team(client, admin)
    _add_member(client, admin, "member@example.com")
    _add_member(client, admin, "third@example.com")
    by_admin = _share_a_conversation(client, admin)
    by_member = _share_a_conversation(client, member)
    by_third = _share_a_conversation(client, third)
    private = {"share_scope": "private", "recording_share_scope": "private"}

    # 自分で抜ける
    client.delete(f"/teams/me/members/{member.id}", headers=member.headers)
    assert _sharing(client, member, by_member) == private
    assert _sharing(client, third, by_third)["share_scope"] == "team", "ほかの人は変わらない"

    # 管理者に外される
    client.delete(f"/teams/me/members/{third.id}", headers=admin.headers)
    assert _sharing(client, third, by_third) == private

    # チームが消える
    client.delete("/teams/me", headers=admin.headers)
    assert _sharing(client, admin, by_admin) == private


def test_one_team_per_user_is_enforced_by_the_database(
    client: TestClient, admin: LoggedInUser, db_session: Session
) -> None:
    """2 つ目のチームは、事前の確認ではなく DB の一意制約で断る（TEAM-02・TEAM-05、T-21）。

    同時に 2 回作られると、どちらの確認も「まだ入っていない」を読む。
    一意制約なら、後から INSERT した側が必ず失敗する。
    """
    crud_team.create_team(db_session, name="1 つ目", admin_id=admin.id)

    with pytest.raises(crud_team.AlreadyInTeamError):
        crud_team.create_team(db_session, name="2 つ目", admin_id=admin.id)

    assert _my_team(client, admin).json()["name"] == "1 つ目"


def test_other_integrity_errors_are_not_reported_as_already_in_team(
    client: TestClient, admin: LoggedInUser, member: LoggedInUser, db_session: Session
) -> None:
    """一意制約以外の失敗を「すでにチームに入っています」にしない（TEAM-05・TEAM-08）。

    チームが消えた直後の追加（外部キーの失敗）を「別のチームに入っている」と答えると、
    管理者は誤った理由で止まる。
    """
    target = db_session.get(User, member.id)
    assert target is not None

    with pytest.raises(crud_team.TeamNotFoundError):
        crud_team.add_member(db_session, team_id=999_999, user=target)
    with pytest.raises(IntegrityError):
        crud_team.create_team(db_session, name="持ち主のいないチーム", admin_id=999_999)

    assert _my_team(client, member).status_code == 404
