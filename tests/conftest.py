"""pytest の共通設定とフィクスチャ。

conftest.py は pytest が自動で読み込む特殊なファイル。
ここで定義した「フィクスチャ（テストの前準備）」は、
テスト関数の引数名として書くだけで受け取れる。
import は不要。
"""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.engine import engine
from app.db.session import get_db
from app.main import create_app


@pytest.fixture
def db() -> Iterator[Session]:
    """テストが終わると、書き込んだ内容がすべて取り消される DB セッション。

    なぜ必要か:
        登録のテストは users に行を書き込む。取り消さずにおくと、
        2 回目の実行では「登録済み」（409）になり、テストの結果が
        実行回数や順番で変わってしまう。

    仕組み:
        1. 接続を 1 本取り、トランザクションを始める（BEGIN）
        2. その接続を使うセッションを作ってテストに渡す
        3. テストが終わったら、トランザクションを取り消す（ROLLBACK）

    join_transaction_mode="create_savepoint" が要になる:
        API の中では crud が db.commit() を呼ぶ。普通のセッションだと
        commit で本当に確定してしまい、最後の ROLLBACK で取り消せない。
        この指定をすると、セッションの commit / rollback は外側の
        トランザクションの中の「セーブポイント（途中の区切り）」に対して行われ、
        外側のトランザクションは確定しないまま残る。
        詳しくは docs/05-auth.md §10.3。
    """
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
        # アプリの SessionLocal と同じ設定にそろえる（app/db/engine.py）
        expire_on_commit=False,
        autoflush=False,
    )
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()


@pytest.fixture
def client(db: Session) -> Iterator[TestClient]:
    """テスト用の HTTP クライアント。

    TestClient は内部で httpx を使い、実際にサーバーを起動せずに
    アプリへ直接リクエストを渡す。そのため

        - テストが速い（ポートを開かない、プロセスを起こさない）
        - ポートの衝突が起きない
        - CI でサーバーの起動待ちをする必要がない

    get_db の差し替え:
        app.dependency_overrides で、エンドポイントが受け取る DB セッションを
        上の db フィクスチャ（最後に取り消されるセッション）に差し替える。
        テストの中で db を使って DB の中身を確かめると、API が書いた内容が見える
        （同じ接続・同じトランザクションの中にいるため）。

    with 文で囲む理由:
        アプリの起動処理・終了処理（lifespan）を実行させるため。

    yield を使う理由:
        yield より前が前準備、後ろが後片付けになる。
        テストが失敗しても後片付けは必ず実行される。
    """
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as test_client:
        yield test_client
