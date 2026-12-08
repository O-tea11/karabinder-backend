"""ユーザー登録・ログイン・/users/me の API テスト。

仕様書 docs/specs/auth.md §9 の受け入れ条件（T-01〜T-14、T-16）に対応する。
各テストの docstring の先頭に、対応するテストの ID を書いている。

本物の PostgreSQL に接続し、テストごとに書き込みを取り消す
（conftest.py の db_session フィクスチャ）。
"""

import time
from collections.abc import Callable
from typing import Any

import jwt
import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import security
from app.core.config import get_settings
from app.models import User

EMAIL = "taro@example.com"
PASSWORD = "correct horse battery staple"


def register(client: TestClient, email: str = EMAIL, password: str = PASSWORD) -> Response:
    return client.post("/auth/register", json={"email": email, "password": password})


def login(client: TestClient, username: str = EMAIL, password: str = PASSWORD) -> Response:
    # data= で送ると application/x-www-form-urlencoded になる（仕様書 §5.2）
    return client.post("/auth/login", data={"username": username, "password": password})


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ================================================================ 登録


def test_register_returns_user_without_password(client: TestClient) -> None:
    """T-01: 201 と UserRead が返り、パスワードもハッシュも含まれない。"""
    response = register(client)

    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"id", "email", "created_at"}
    assert body["email"] == EMAIL
    assert isinstance(body["id"], int)
    # タイムゾーン付きの ISO 8601
    assert body["created_at"].endswith(("Z", "+00:00"))


def test_register_normalizes_email(client: TestClient, db_session: Session) -> None:
    """T-02: 大文字と前後の空白を含むメールアドレスは、小文字・空白なしで保存される。"""
    response = register(client, email="  Taro@Example.COM ")

    assert response.status_code == 201
    assert response.json()["email"] == EMAIL
    assert db_session.scalar(select(User.email)) == EMAIL


@pytest.mark.parametrize("second_email", [EMAIL, "TARO@example.com"])
def test_register_duplicate_email_conflicts(client: TestClient, second_email: str) -> None:
    """T-03: 同じメールアドレス（大文字小文字だけが違う場合を含む）の 2 回目は 409。"""
    assert register(client).status_code == 201

    response = register(client, email=second_email)

    assert response.status_code == 409
    assert response.json() == {"detail": "このメールアドレスは既に登録されています"}


def test_register_after_conflict_still_works(client: TestClient) -> None:
    """409 の後も、同じリクエストの中で使った DB セッションが壊れず、次の登録ができる。"""
    register(client)
    register(client)

    assert register(client, email="hanako@example.com").status_code == 201


@pytest.mark.parametrize(
    ("password", "expected_status"),
    [
        ("a" * 7, 422),
        ("a" * 8, 201),
        ("a" * 128, 201),
        ("a" * 129, 422),
        # 長さは文字数で数える（UTF-8 のバイト数ではない）
        ("あ" * 8, 201),
    ],
)
def test_register_password_length(client: TestClient, password: str, expected_status: int) -> None:
    """T-04: パスワードは 8〜128 文字。"""
    response = register(client, password=password)

    assert response.status_code == expected_status


@pytest.mark.parametrize(
    "email",
    ["not-an-email", "taro@", "@example.com", "", f"{'a' * 250}@example.com"],
)
def test_register_invalid_email(client: TestClient, email: str) -> None:
    """T-05: メールアドレスの形式が不正、または 255 文字を超えると 422。"""
    response = register(client, email=email)

    assert response.status_code == 422


def test_register_requires_fields(client: TestClient) -> None:
    assert client.post("/auth/register", json={"email": EMAIL}).status_code == 422
    assert client.post("/auth/register", json={"password": PASSWORD}).status_code == 422


def test_register_stores_argon2id_hash(client: TestClient, db_session: Session) -> None:
    """T-06: 保存されるのは Argon2id のハッシュで、平文ではない。"""
    register(client)

    hashed = db_session.scalar(select(User.hashed_password))

    assert hashed is not None
    assert hashed.startswith("$argon2id$")
    assert PASSWORD not in hashed


# ================================================================ ログイン


def test_login_returns_token(client: TestClient) -> None:
    """T-07: 200、token_type は bearer、expires_in は設定どおり、Cache-Control: no-store。"""
    register(client)

    response = login(client)

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"access_token", "token_type", "expires_in"}
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == get_settings().access_token_expire_minutes * 60
    assert response.headers["cache-control"] == "no-store"


def test_login_is_case_insensitive_for_email(client: TestClient) -> None:
    """T-08: 登録時と大文字小文字が違うメールアドレスでもログインできる。"""
    register(client)

    response = login(client, username="  TARO@Example.com ")

    assert response.status_code == 200


def test_login_failures_are_indistinguishable(client: TestClient) -> None:
    """T-09: パスワード違いと存在しないユーザーで、401 の応答が完全に同じ。"""
    register(client)

    wrong_password = login(client, password="wrong password")
    unknown_user = login(client, username="nobody@example.com")

    for response in (wrong_password, unknown_user):
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
    assert wrong_password.json() == unknown_user.json()
    assert wrong_password.json() == {"detail": "メールアドレスまたはパスワードが正しくありません"}


@pytest.fixture
def verify_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """security.verify_password が呼ばれた回数を記録する。

    本物の関数を呼んだうえで、呼ばれたことだけを記録する（照合そのものは置き換えない）。
    """
    calls: list[str] = []
    original: Callable[[str, str], bool] = security.verify_password

    def spy(password: str, hashed_password: str) -> bool:
        calls.append(hashed_password)
        return original(password, hashed_password)

    monkeypatch.setattr(security, "verify_password", spy)
    return calls


def test_login_unknown_user_still_verifies_password(
    client: TestClient, verify_calls: list[str]
) -> None:
    """T-10: 存在しないユーザーでも、ダミーハッシュとの照合を行う（応答時間をそろえる）。"""
    response = login(client, username="nobody@example.com")

    assert response.status_code == 401
    assert verify_calls == [security.dummy_password_hash()]


def test_login_too_long_password_skips_verification(
    client: TestClient, verify_calls: list[str]
) -> None:
    """T-11: 129 文字のパスワードは照合せずに 401。"""
    register(client)

    response = login(client, password="a" * 129)

    assert response.status_code == 401
    assert verify_calls == []


def test_login_requires_fields(client: TestClient) -> None:
    assert client.post("/auth/login", data={"username": EMAIL}).status_code == 422
    assert client.post("/auth/login", data={"password": PASSWORD}).status_code == 422


def test_login_does_not_accept_json(client: TestClient) -> None:
    """ログインはフォーム形式だけを受け付ける（JSON で送ると項目が無い扱いで 422）。"""
    register(client)

    response = client.post("/auth/login", json={"username": EMAIL, "password": PASSWORD})

    assert response.status_code == 422


def test_login_token_payload(client: TestClient) -> None:
    """T-12: トークンのペイロードは sub・iat・exp だけで、exp - iat が設定どおり。"""
    user_id = register(client).json()["id"]

    token = login(client).json()["access_token"]
    payload = jwt.decode(token, options={"verify_signature": False})

    assert set(payload) == {"sub", "iat", "exp"}
    assert payload["sub"] == str(user_id)
    assert payload["exp"] - payload["iat"] == get_settings().access_token_expire_minutes * 60


# ================================================================ /users/me


def test_me_returns_current_user(client: TestClient) -> None:
    """T-13: 有効なトークンで、ログインしたユーザーが返る。"""
    registered = register(client).json()
    token = login(client).json()["access_token"]

    response = client.get("/users/me", headers=bearer(token))

    assert response.status_code == 200
    assert response.json() == registered


def test_me_without_header(client: TestClient) -> None:
    """T-14: Authorization ヘッダーが無いと、FastAPI の既定の 401。"""
    response = client.get("/users/me")

    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
    assert response.headers["www-authenticate"] == "Bearer"


def _claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {"iat": now, "exp": now + 600}
    claims.update(overrides)
    return {k: v for k, v in claims.items() if v is not None}


def _expired_claims(sub: str) -> dict[str, Any]:
    now = int(time.time())
    return _claims(sub=sub, iat=now - 600, exp=now - 1)


def _sign(payload: dict[str, Any], key: str | None = None) -> str:
    return jwt.encode(payload, key or get_settings().jwt_secret_key, algorithm="HS256")


@pytest.mark.parametrize(
    "make_token",
    [
        pytest.param(lambda uid: _sign(_expired_claims(sub=uid)), id="期限切れ"),
        pytest.param(lambda uid: _sign(_claims(sub=uid), key="y" * 32), id="署名の鍵が違う"),
        pytest.param(
            lambda uid: jwt.encode(_claims(sub=uid), key=None, algorithm="none"),
            id="alg-none",
        ),
        pytest.param(lambda uid: _sign(_claims()), id="sub が無い"),
        pytest.param(lambda uid: _sign(_claims(sub="abc")), id="sub が整数でない"),
        pytest.param(lambda uid: _sign(_claims(sub="999999999")), id="存在しないユーザー"),
        pytest.param(lambda uid: "not-a-jwt", id="JWT の形をしていない"),
    ],
)
def test_me_rejects_invalid_tokens(client: TestClient, make_token: Callable[[str], str]) -> None:
    """T-14 / AUTH-13: 不正なトークンはすべて同じ 401 になり、理由を区別しない。"""
    user_id = str(register(client).json()["id"])

    response = client.get("/users/me", headers=bearer(make_token(user_id)))

    assert response.status_code == 401
    assert response.json() == {"detail": "認証情報を確認できませんでした"}
    assert response.headers["www-authenticate"] == "Bearer"


# ================================================================ OpenAPI


def test_openapi_contains_auth(client: TestClient) -> None:
    """T-16: 3 つのパスと OAuth2PasswordBearer のセキュリティスキームが載っている。"""
    schema = client.get("/openapi.json").json()

    assert "post" in schema["paths"]["/auth/register"]
    assert "post" in schema["paths"]["/auth/login"]
    assert "get" in schema["paths"]["/users/me"]

    schemes = schema["components"]["securitySchemes"]
    assert schemes["OAuth2PasswordBearer"]["type"] == "oauth2"
    assert schemes["OAuth2PasswordBearer"]["flows"]["password"]["tokenUrl"] == "/auth/login"
    # /users/me にはセキュリティの指定があり、/docs で鍵のマークが付く
    assert schema["paths"]["/users/me"]["get"]["security"] == [{"OAuth2PasswordBearer": []}]
