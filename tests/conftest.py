"""pytest の共通設定とフィクスチャ。

conftest.py は pytest が自動で読み込む特殊なファイル。
ここで定義した「フィクスチャ（テストの前準備）」は、
テスト関数の引数名として書くだけで受け取れる。import は不要。

このファイルが解決している問題:
    テストが本物の PostgreSQL に接続するため、何もしないと
    テストで作ったデータが DB に残り続ける。

        - 2 回目の実行で「名刺が 1 件あるはず」のテストが 2 件見つけて失敗する
        - テストの実行順によって結果が変わる
        - 開発中に自分で登録したデータが混ざる

    そこで「テストごとにトランザクションを開き、終了時に必ず巻き戻す」
    仕組みを用意している（下記 db_session）。
"""

import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.storage import ensure_bucket, get_client
from app.db.engine import engine
from app.db.session import get_db
from app.main import create_app


@pytest.fixture
def db_session() -> Iterator[Session]:
    """テスト用の DB セッション。テストが終わったら変更を全て巻き戻す。

    仕組み:
        1. engine から接続を 1 本取り出す
        2. その接続でトランザクションを開始する（まだ commit しない）
        3. この接続に紐づけた Session をテストに渡す
        4. テスト終了後、トランザクションを rollback する
           → テスト中に INSERT した行は DB に残らない

    join_transaction_mode="create_savepoint" について:
        アプリのコード（crud 層）は内部で db.commit() を呼ぶ。
        普通に Session を作ると、この commit が本当に確定してしまい、
        外側の rollback では戻せない。

        この指定をすると、Session の commit は「SAVEPOINT の解放」として
        扱われ、外側のトランザクションは開いたままになる。
        そのため、アプリ側のコードを変えずに（commit を消したりせずに）
        テストの後片付けができる。

        SAVEPOINT は「トランザクションの中に作る戻り先」の仕組みで、
        PostgreSQL が標準で持っている機能。

    なぜ「テスト用の DB を別に作る」方式にしないのか:
        テストごとにテーブルを作り直す（create_all / drop_all）方式もあるが、
        テーブルが増えると遅くなり、Alembic のマイグレーションとも
        定義が二重管理になる。巻き戻し方式なら、実際に適用された
        マイグレーション後の DB をそのまま使えるので、本番との差が出ない。
    """
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(
        bind=connection,
        expire_on_commit=False,
        autoflush=False,
        join_transaction_mode="create_savepoint",
    )
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()


@pytest.fixture
def client(db_session: Session) -> Iterator[TestClient]:
    """テスト用の HTTP クライアント。

    TestClient は内部で httpx を使い、実際にサーバーを起動せずに
    アプリへ直接リクエストを渡す。そのため

        - テストが速い（ポートを開かない、プロセスを起こさない）
        - ポートの衝突が起きない
        - CI でサーバーの起動待ちをする必要がない

    dependency_overrides について:
        アプリ本体は get_db で「本物のセッション」を作るが、ここでは
        巻き戻し用の db_session を返す関数に差し替えている。
        これにより、API 経由で登録したデータもテスト終了時に消える。

        Phase 1 の /health のテストで設定（get_settings）を差し替えたのと
        同じ仕組み。依存性注入にしておく最大の利点がこれ。

    create_app() を毎回呼ぶ理由:
        アプリのインスタンスをテストごとに作り直すことで、
        ここで入れた差し替えが他のテストに残らない。

    with 文で囲む理由:
        アプリの起動処理・終了処理（lifespan）を実行させるため。
    """
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db_session

    with TestClient(app) as test_client:
        yield test_client


# テスト専用のバケット。開発中に置いたファイル（karabinder バケット）を汚さないため
TEST_STORAGE_BUCKET = "karabinder-test"


@dataclass(frozen=True)
class StorageTestContext:
    """ストレージのテストで使う設定と、キーの作り方。"""

    settings: Settings
    prefix: str

    def key(self, name: str) -> str:
        """このテストだけの接頭辞を付けたキーを返す（他のテストとぶつからない）。"""
        return f"{self.prefix}/{name}"


@pytest.fixture
def storage() -> Iterator[StorageTestContext]:
    """テスト用のバケットを用意し、テストが終わったら置いたオブジェクトを消す。

    DB の db_session と同じく「テストの後に何も残さない」ための仕組み。
    ストレージにはロールバックが無いので、テストごとにランダムな接頭辞を決め、
    最後にその接頭辞のオブジェクトをすべて消す。仕様は docs/specs/storage.md §7。
    """
    settings = get_settings().model_copy(update={"storage_bucket": TEST_STORAGE_BUCKET})
    ensure_bucket(settings=settings)
    context = StorageTestContext(settings=settings, prefix=f"test-{uuid.uuid4().hex}")
    try:
        yield context
    finally:
        client = get_client(settings)
        listed = client.list_objects_v2(Bucket=TEST_STORAGE_BUCKET, Prefix=context.prefix)
        for item in listed.get("Contents", []):
            client.delete_object(Bucket=TEST_STORAGE_BUCKET, Key=item["Key"])
