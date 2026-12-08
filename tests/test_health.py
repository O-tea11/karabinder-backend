"""GET /health のテスト。

確認しているのは次の 3 点。
    1. 200 で、期待した形の JSON が返るか
    2. 依存性注入（Depends）が差し替え可能になっているか
    3. OpenAPI 仕様にエンドポイントが載っているか（フロントの型生成の前提）
"""

from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.main import create_app


def test_health_returns_ok(client: TestClient) -> None:
    """正常に応答し、設定値が反映されていること。

    引数の client は conftest.py のフィクスチャが渡してくれる。
    """
    response = client.get("/health")

    assert response.status_code == 200

    body = response.json()
    assert body["status"] == "ok"
    assert body["app_name"] == "Karabinder API"
    assert body["environment"] == "local"


def test_health_reflects_overridden_settings() -> None:
    """依存を差し替えると、その値が応答に反映されること。

    dependency_overrides は FastAPI が用意している「依存の差し替え」機構。
    get_settings の代わりに別の関数を使わせることで、.env を書き換えずに
    設定を変えたときの挙動をテストできる。

    Phase 2 以降では、この仕組みで get_db を「テスト用 DB を返す関数」に
    差し替える。依存性注入を使う最大の利点がこれ。
    """
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings(
        app_name="テスト用アプリ",
        environment="staging",
        # local 以外では既定の署名鍵を使えないため、明示的に渡す（docs/specs/auth.md AUTH-18）
        jwt_secret_key="x" * 32,
        storage_secret_key="storage-secret-for-test",
    )

    with TestClient(app) as client:
        body = client.get("/health").json()

    assert body["app_name"] == "テスト用アプリ"
    assert body["environment"] == "staging"


def test_openapi_contains_health(client: TestClient) -> None:
    """OpenAPI 仕様に /health が含まれていること。

    フロントエンドはこの仕様（/openapi.json）から TypeScript の型を生成する。
    エンドポイントが仕様に載らない状態に気づけるよう、テストで固定しておく。
    """
    schema = client.get("/openapi.json").json()

    assert "/health" in schema["paths"]
    assert "get" in schema["paths"]["/health"]


def test_health_db_returns_revision(client: TestClient) -> None:
    """DB に接続でき、適用済みのマイグレーションが返ること。

    このテストは実際に PostgreSQL へ接続する（モックしない）。

    なぜ本物の DB を使うのか:
        接続設定・ドライバ・型の扱いは「本物に繋いで初めて分かる」部分が多い。
        モックで置き換えると、SQL の書き間違いや timestamptz の扱いの差異を
        検出できない。ローカルでは docker compose、CI では service コンテナで
        PostgreSQL を用意する。

    前提:
        docker compose up -d で DB が起動し、alembic upgrade head が
        適用されていること。未適用の場合は 503 が返るため、このテストは失敗する。
    """
    response = client.get("/health/db")

    assert response.status_code == 200

    body = response.json()
    assert body["status"] == "ok"
    # リビジョンは 12 桁程度のランダムな文字列。値は変わるので存在だけを確認する
    assert isinstance(body["migration_revision"], str)
    assert body["migration_revision"]
