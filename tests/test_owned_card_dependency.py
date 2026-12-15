"""OwnedCard 依存関係のテスト。

Issue #53 に対応する。「名刺を取得して、無ければ 404」を
app/api/deps.py の get_owned_card にまとめた。

機能の変更ではないので、既存のテスト（名刺・会話記録・メモ・画像）が
そのまま通ることが第一の基準になる。このファイルでは、
依存関係にまとめたことで生まれた「全エンドポイントで共通の約束」と、
変わった 1 点（検証の順番）を確かめる。
"""

import pytest
from fastapi.testclient import TestClient

from tests.auth_helpers import LoggedInUser, log_in_new_user

# 名刺にひもづく（URL に {card_id} を持つ）エンドポイント。
# 依存関係を使っているので、どれも同じ 404 を返すはずである。
CARD_SCOPED_ENDPOINTS = [
    ("GET", ""),
    ("PATCH", ""),
    ("DELETE", ""),
    ("POST", "/conversations"),
    ("GET", "/conversations"),
    ("POST", "/notes"),
    ("POST", "/image"),
    ("GET", "/image"),
]


@pytest.fixture
def other(client: TestClient) -> LoggedInUser:
    return log_in_new_user(client, "other@example.com")


@pytest.fixture
def card_id(auth_client: TestClient) -> int:
    response = auth_client.post("/cards", json={"name": "山田太郎"})
    assert response.status_code == 201, response.text
    created: int = response.json()["id"]
    return created


@pytest.mark.parametrize(("method", "suffix"), CARD_SCOPED_ENDPOINTS)
def test_missing_card_returns_the_same_404(
    auth_client: TestClient, method: str, suffix: str
) -> None:
    """存在しない名刺では、どのエンドポイントも同じ 404 を返すこと。

    文面まで揃えている理由:
        ばらつくと、フロントが「どのエンドポイントから来た 404 か」で
        表示を分けたくなってしまう（docs/specs/cards.md CARD-10）。
    """
    response = auth_client.request(method, f"/cards/999999{suffix}", json={})

    assert response.status_code == 404
    assert response.json() == {"detail": "名刺が見つかりません (id=999999)"}


@pytest.mark.parametrize(("method", "suffix"), CARD_SCOPED_ENDPOINTS)
def test_another_users_card_returns_the_same_404(
    auth_client: TestClient, other: LoggedInUser, method: str, suffix: str
) -> None:
    """他のユーザーの名刺でも、存在しない場合と同じ 404（本文も同じ）になること。

    403 にすると「その id の名刺は存在する」ことが分かってしまう（CARD-47）。
    """
    response = auth_client.post("/cards", json={"name": "山田太郎"})
    assert response.status_code == 201
    card_id = response.json()["id"]

    response = auth_client.request(
        method, f"/cards/{card_id}{suffix}", json={}, headers=other.headers
    )

    assert response.status_code == 404
    assert response.json() == {"detail": f"名刺が見つかりません (id={card_id})"}


@pytest.mark.parametrize(("method", "suffix"), CARD_SCOPED_ENDPOINTS)
def test_requires_login(client: TestClient, method: str, suffix: str) -> None:
    """未ログインでは、名刺の確認より先に 401 になること。

    依存関係の連鎖（get_owned_card → CurrentUser）により、
    トークンの検証が先に行われる。存在しない名刺でも 404 ではなく 401。
    """
    response = client.request(method, f"/cards/999999{suffix}", json={})

    assert response.status_code == 401


@pytest.mark.parametrize("card_id_text", ["abc", "1.5", "0x1"])
def test_non_numeric_card_id_returns_422(auth_client: TestClient, card_id_text: str) -> None:
    """card_id が整数でない場合は 404 ではなく 422 になること（CARD-11）。

    依存関係の引数が `card_id: int` なので、FastAPI が
    get_owned_card を呼ぶ前に型を検証して 422 を返す。
    """
    response = auth_client.get(f"/cards/{card_id_text}/conversations")

    assert response.status_code == 422


def test_missing_card_wins_over_an_invalid_body(auth_client: TestClient) -> None:
    """存在しない名刺に不正な本文を送ると、422 ではなく 404 になること。

    この PR で変わった点（Issue #53 の「挙動が変わる点」）:
        これまでは本文の検証が先に行われ、422 が返っていた。
        名刺の確認を依存関係に移したことで、FastAPI は
        依存関係を解決する段階で 404 を投げるようになった。

    404 の方が適切だと判断した理由:
        触れない名刺について「本文のどこが悪いか」を答える必要がない。
        存在を知らせないという方針（CARD-47）と向きが揃う。

    フロントへの影響:
        正しい本文を送る限り現れない。エラーの経路だけの違い。
    """
    # 本文が不正（met_at が日時として読めない）かつ名刺が存在しない
    response = auth_client.post("/cards/999999/conversations", json={"met_at": "こわれた日時"})

    assert response.status_code == 404

    # 名刺が存在すれば、これまでどおり本文の検証で 422 になる
    card_id = auth_client.post("/cards", json={"name": "山田太郎"}).json()["id"]
    response = auth_client.post(f"/cards/{card_id}/conversations", json={"met_at": "こわれた日時"})

    assert response.status_code == 422


def test_card_id_stays_in_the_openapi_parameters(auth_client: TestClient) -> None:
    """card_id が OpenAPI のパスパラメータとして残っていること。

    route の引数から card_id を外したので、仕様から消えると
    フロントの生成する呼び出しが壊れる（URL を組み立てられなくなる）。
    依存関係の引数として宣言されているため、FastAPI はこれを
    パスパラメータとして拾う。
    """
    schema = auth_client.get("/openapi.json").json()

    for method, suffix in CARD_SCOPED_ENDPOINTS:
        operation = schema["paths"][f"/cards/{{card_id}}{suffix}"][method.lower()]
        names = [param["name"] for param in operation["parameters"]]
        assert "card_id" in names, f"{method} /cards/{{card_id}}{suffix} に card_id が無い"
        assert "404" in operation["responses"], f"{method} {suffix} の 404 が仕様から消えた"
