"""テストでユーザーを登録してログインするための関数。

conftest.py のフィクスチャ（logged_in_user・auth_client）と、
2 人目のユーザーが必要なテスト（tests/test_cards_owner.py）の両方から使う。
"""

from dataclasses import dataclass

from fastapi.testclient import TestClient

TEST_PASSWORD = "correct horse battery staple"


@dataclass(frozen=True)
class LoggedInUser:
    """ログイン済みのユーザー。headers をリクエストに付けると、このユーザーとして呼べる。"""

    id: int
    email: str
    headers: dict[str, str]


def log_in_new_user(client: TestClient, email: str) -> LoggedInUser:
    """ユーザーを登録してログインし、ID と認証ヘッダーを返す。

    API を通して登録・ログインする理由:
        DB に直接ユーザーを入れてトークンを自分で作ると、本物のログインの流れ
        （パスワードの検証、トークンの発行）を通らないテストになるため。
        DB はテストごとに巻き戻るので、後片付けは要らない。
    """
    registered = client.post("/auth/register", json={"email": email, "password": TEST_PASSWORD})
    assert registered.status_code == 201, registered.text
    logged_in = client.post("/auth/login", data={"username": email, "password": TEST_PASSWORD})
    assert logged_in.status_code == 200, logged_in.text
    token = logged_in.json()["access_token"]
    return LoggedInUser(
        id=registered.json()["id"],
        email=email,
        headers={"Authorization": f"Bearer {token}"},
    )
