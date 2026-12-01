"""pytest の共通設定とフィクスチャ。

conftest.py は pytest が自動で読み込む特殊なファイル。
ここで定義した「フィクスチャ（テストの前準備）」は、
テスト関数の引数名として書くだけで受け取れる。
import は不要。
"""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def client() -> Iterator[TestClient]:
    """テスト用の HTTP クライアント。

    TestClient は内部で httpx を使い、実際にサーバーを起動せずに
    アプリへ直接リクエストを渡す。そのため

        - テストが速い（ポートを開かない、プロセスを起こさない）
        - ポートの衝突が起きない
        - CI でサーバーの起動待ちをする必要がない

    with 文で囲む理由:
        アプリの起動処理・終了処理（lifespan）を実行させるため。
        Phase 2 以降で DB 接続プールの初期化などをここに入れると、
        with の有無で挙動が変わる。今のうちから正しい書き方にしておく。

    yield を使う理由:
        yield より前が前準備、後ろが後片付けになる。
        テストが失敗しても後片付けは必ず実行される。
    """
    with TestClient(create_app()) as test_client:
        yield test_client
