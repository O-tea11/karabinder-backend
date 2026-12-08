"""名刺の持ち主（ログインユーザーごとに分ける）のテスト。

仕様書 docs/specs/cards.md 第 10 章（CARD-43〜51）に対応する。
Issue #17 の完了条件「ユーザー A の名刺を、ユーザー B が取得・編集・削除できない」を確認する。

登場するユーザー:
    logged_in_user … 「自分」。auth_client はこのユーザーとしてリクエストを送る
    other          … 「他のユーザー」。headers=other.headers を付けてリクエストを送る
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import ForeignKey, delete, select
from sqlalchemy.orm import Session

from app.models.card import Card
from app.models.user import User
from tests.auth_helpers import LoggedInUser, log_in_new_user


@pytest.fixture
def other(client: TestClient) -> LoggedInUser:
    return log_in_new_user(client, "other@example.com")


def _create(client: TestClient, name: str, headers: dict[str, str] | None = None) -> int:
    response = client.post("/cards", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    card_id: int = response.json()["id"]
    return card_id


# ================================================================ ログイン必須（CARD-44）


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/cards"),
        ("GET", "/cards"),
        ("GET", "/cards/1"),
        ("PATCH", "/cards/1"),
        ("DELETE", "/cards/1"),
    ],
)
def test_card_endpoints_require_login(client: TestClient, method: str, path: str) -> None:
    """未ログインでは、名刺のどのエンドポイントも 401 になる。"""
    response = client.request(method, path, json={"name": "山田太郎"})

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_card_endpoints_reject_invalid_token(client: TestClient) -> None:
    response = client.get("/cards", headers={"Authorization": "Bearer not-a-token"})

    assert response.status_code == 401


# ================================================================ 登録（CARD-45）


def test_create_sets_owner_to_current_user(
    auth_client: TestClient, logged_in_user: LoggedInUser, db_session: Session
) -> None:
    card_id = _create(auth_client, "山田太郎")

    card = db_session.get(Card, card_id)
    assert card is not None
    assert card.owner_id == logged_in_user.id


def test_create_ignores_owner_id_in_body(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    other: LoggedInUser,
    db_session: Session,
) -> None:
    """本文で他人を持ち主に指定しても、持ち主はログイン中のユーザーになる。"""
    response = auth_client.post("/cards", json={"name": "山田太郎", "owner_id": other.id})

    assert response.status_code == 201
    card = db_session.get(Card, response.json()["id"])
    assert card is not None
    assert card.owner_id == logged_in_user.id


def test_card_read_has_no_owner_id(auth_client: TestClient) -> None:
    """CARD-49: 出力に owner_id を含めない。"""
    card_id = _create(auth_client, "山田太郎")

    created = auth_client.post("/cards", json={"name": "佐藤花子"}).json()
    fetched = auth_client.get(f"/cards/{card_id}").json()
    listed = auth_client.get("/cards").json()

    assert "owner_id" not in created
    assert "owner_id" not in fetched
    assert all("owner_id" not in card for card in listed)


# ================================================================ 一覧・検索（CARD-46）


def test_list_returns_only_own_cards(auth_client: TestClient, other: LoggedInUser) -> None:
    mine = _create(auth_client, "自分の名刺")
    theirs = _create(auth_client, "他人の名刺", headers=other.headers)

    my_list = auth_client.get("/cards").json()
    their_list = auth_client.get("/cards", headers=other.headers).json()

    assert [card["id"] for card in my_list] == [mine]
    assert [card["id"] for card in their_list] == [theirs]


def test_search_returns_only_own_cards(auth_client: TestClient, other: LoggedInUser) -> None:
    mine = _create(auth_client, "山田太郎")
    _create(auth_client, "山田次郎", headers=other.headers)

    response = auth_client.get("/cards", params={"q": "山田"})

    assert [card["id"] for card in response.json()] == [mine]


# ================================================================ 他人の名刺は 404（CARD-47）


def _not_found_body(card_id: int) -> dict[str, str]:
    return {"detail": f"名刺が見つかりません (id={card_id})"}


def test_cannot_get_other_users_card(auth_client: TestClient, other: LoggedInUser) -> None:
    """他人の名刺は、存在しない名刺と同じ 404 になる（存在自体を知らせない）。"""
    theirs = _create(auth_client, "他人の名刺", headers=other.headers)
    missing = theirs + 1000

    others_response = auth_client.get(f"/cards/{theirs}")
    missing_response = auth_client.get(f"/cards/{missing}")

    assert others_response.status_code == missing_response.status_code == 404
    assert others_response.json() == _not_found_body(theirs)
    assert missing_response.json() == _not_found_body(missing)


def test_cannot_update_other_users_card(
    auth_client: TestClient, other: LoggedInUser, db_session: Session
) -> None:
    theirs = _create(auth_client, "他人の名刺", headers=other.headers)

    response = auth_client.patch(f"/cards/{theirs}", json={"name": "書き換えた"})

    assert response.status_code == 404
    assert response.json() == _not_found_body(theirs)
    db_session.expire_all()
    card = db_session.get(Card, theirs)
    assert card is not None
    assert card.name == "他人の名刺"


def test_cannot_delete_other_users_card(
    auth_client: TestClient, other: LoggedInUser, db_session: Session
) -> None:
    theirs = _create(auth_client, "他人の名刺", headers=other.headers)

    response = auth_client.delete(f"/cards/{theirs}")

    assert response.status_code == 404
    assert response.json() == _not_found_body(theirs)
    db_session.expire_all()
    assert db_session.get(Card, theirs) is not None
    # 持ち主からは、今までどおり見える
    assert auth_client.get(f"/cards/{theirs}", headers=other.headers).status_code == 200


# ================================================================ 持ち主は変えられない（CARD-48）


def test_update_cannot_change_owner(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    other: LoggedInUser,
    db_session: Session,
) -> None:
    card_id = _create(auth_client, "山田太郎")

    response = auth_client.patch(f"/cards/{card_id}", json={"owner_id": other.id})

    assert response.status_code == 200
    db_session.expire_all()
    card = db_session.get(Card, card_id)
    assert card is not None
    assert card.owner_id == logged_in_user.id


# ================================================================ 列とユーザーの削除（CARD-43、51）


def test_owner_id_column_definition() -> None:
    """CARD-43: users.id への外部キーで、NULL 不可、インデックスあり、ON DELETE CASCADE。"""
    column = Card.__table__.c.owner_id

    assert column.nullable is False
    assert column.index is True
    (foreign_key,) = column.foreign_keys
    assert isinstance(foreign_key, ForeignKey)
    assert foreign_key.target_fullname == "users.id"
    assert foreign_key.ondelete == "CASCADE"


def test_deleting_user_deletes_their_cards(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    other: LoggedInUser,
    db_session: Session,
) -> None:
    """CARD-51: ユーザーを消すと、そのユーザーの名刺も DB が消す。他人の名刺は残る。"""
    _create(auth_client, "自分の名刺1")
    _create(auth_client, "自分の名刺2")
    theirs = _create(auth_client, "他人の名刺", headers=other.headers)

    # アカウント削除の API はまだ無いので、SQL で直接ユーザーを消す。
    # ORM の db.delete(user) ではなく DELETE 文にするのは、SQLAlchemy ではなく
    # DB の外部キー（ON DELETE CASCADE）が名刺を消していることを確かめるため
    db_session.execute(delete(User).where(User.id == logged_in_user.id))
    db_session.flush()
    db_session.expire_all()

    remaining = db_session.scalars(select(Card.id)).all()
    assert remaining == [theirs]


# ================================================================ OpenAPI


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/cards"),
        ("get", "/cards"),
        ("get", "/cards/{card_id}"),
        ("patch", "/cards/{card_id}"),
        ("delete", "/cards/{card_id}"),
    ],
)
def test_openapi_marks_card_endpoints_as_secured(
    client: TestClient, method: str, path: str
) -> None:
    """/docs の鍵マークとフロントの型生成のため、ログインが必要なことが OpenAPI に載る。"""
    operation = client.get("/openapi.json").json()["paths"][path][method]

    assert operation["security"] == [{"OAuth2PasswordBearer": []}]
