"""pytest の共通設定とフィクスチャ。

conftest.py は pytest が自動で読み込む特殊なファイル。
ここで定義した「フィクスチャ（テストの前準備）」は、
テスト関数の引数名として書くだけで受け取れる。import は不要。

このファイルが解決している問題:
    テストが本物の PostgreSQL に接続するため、2 つの向きの混ざりが起きる。

        (1) テストが作ったデータが DB に残る
            → 2 回目の実行で「1 件あるはず」のテストが 2 件見つけて失敗する
            → テストの実行順によって結果が変わる

        (2) DB にすでにあるデータがテストに混ざる
            → 開発中に /docs から登録した名刺が一覧や検索の結果に現れ、
              実装は正しいのにテストが失敗する

    どちらも「テストごとにトランザクションを開き、その中で全テーブルを
    空にしてから渡し、終了時に必ず巻き戻す」ことで解決している（下記 db_session）。
    空にする操作も巻き戻るので、開発中のデータは消えない。
"""

import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.api.deps import get_job_queue, get_storage_settings
from app.core.config import Settings, get_settings
from app.core.storage import ensure_bucket, get_client
from app.db.base import Base
from app.db.engine import engine
from app.db.session import get_db
from app.main import create_app
from app.workers.queue import get_queue, get_redis
from tests.auth_helpers import LoggedInUser, log_in_new_user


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

    渡す前に全テーブルを空にする理由:
        巻き戻しだけでは「テストがデータを残さない」ことしか保証できない。
        「テストを始めるときに DB が空である」ことは別の問題で、
        開発中に /docs から名刺を 1 件登録してあるだけで、
        一覧や検索の件数を確かめるテストが 12 件落ちる。

        そこで、トランザクションを開いた直後に全テーブルの行を消す。
        この DELETE も最後の rollback で元に戻るため、
        手元で登録したデータは消えない（テストから見えなくなるだけ）。

        消す順番を逆にしているのは、外部キーで参照されている行を
        先に消すと制約違反になるため。sorted_tables は
        「参照される側が先」の順なので、逆から消せば安全。
        alembic_version は Base.metadata に無いので触らない
        （/health/db のテストが読むため、消してはいけない）。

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
        # テストから見える DB を空の状態にそろえる（理由は上の docstring）。
        # この処理も try の中に入れているのは、途中で失敗したときに
        # finally の後片付けを必ず通すため。外に置くと、接続を返さずに
        # 例外が上がり、プールの接続（既定で最大 15 本）を使い切った時点で
        # 「接続待ち」になって、本当の原因が出なくなる
        for table in reversed(Base.metadata.sorted_tables):
            session.execute(delete(table))

        # ここで commit する理由:
        #   join_transaction_mode="create_savepoint" では、Session の commit は
        #   SAVEPOINT の解放として扱われる（外側のトランザクションは開いたまま）。
        #   この 1 行があると、空にした状態が「テストの中の rollback」で
        #   巻き戻らなくなる。
        #
        #   これが無いと、テストが db_session.rollback() を呼んだ時点で
        #   空にした DELETE まで巻き戻り、開発中に登録したデータが
        #   テストから見えるようになる（PR #44 で直した混ざりが再発する）。
        #   IntegrityError を確かめるテストは、失敗した flush のあと
        #   セッションを使えるようにするために rollback を呼ぶので、
        #   実際に起きる経路である。
        #
        #   最後の transaction.rollback() は外側のトランザクションを巻き戻すため、
        #   この commit があっても手元のデータは消えない。
        session.commit()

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
    # ジョブキューも、開発用（Redis の DB 0）ではなくテスト用（DB 15）を使う。
    # 差し替えるだけで、ジョブの API を呼ばないテストでは Redis に接続しない
    app.dependency_overrides[get_job_queue] = lambda: get_queue(_job_test_settings())
    # 名刺画像も、開発用のバケットではなくテスト用のバケットに置く（docs/specs/card-image.md §7）。
    # これも差し替えるだけで、画像の API を呼ばないテストではストレージに接続しない
    app.dependency_overrides[get_storage_settings] = _storage_test_settings

    with TestClient(app) as test_client:
        yield test_client


# テスト専用のバケット。開発中に置いたファイル（karabinder バケット）を汚さないため
TEST_STORAGE_BUCKET = "karabinder-test"


def _storage_test_settings() -> Settings:
    return get_settings().model_copy(update={"storage_bucket": TEST_STORAGE_BUCKET})


# API が自分でキーを決めるものの接頭辞。
#   名刺画像 … cards/{id}/image（docs/specs/card-image.md IMG-02）
#   録音     … conversations/{id}/audio（docs/specs/conversation-audio.md AUD-02）
CARD_IMAGE_PREFIX = "cards/"
CONVERSATION_AUDIO_PREFIX = "conversations/"


def _delete_storage_prefix(settings: Settings, prefix: str) -> None:
    """テスト用のバケットから、その接頭辞のオブジェクトをすべて消す。"""
    client = get_client(settings)
    listed = client.list_objects_v2(Bucket=settings.storage_bucket, Prefix=prefix)
    for item in listed.get("Contents", []):
        client.delete_object(Bucket=settings.storage_bucket, Key=item["Key"])


@pytest.fixture
def image_storage() -> Iterator[Settings]:
    """名刺画像のテスト用に、テスト用のバケットを用意して cards/ 以下を前後で空にする。

    storage フィクスチャとの違い:
        storage はテストごとの接頭辞（test-<uuid>/）の下にキーを作れるが、
        名刺画像の API はキーを自分で決める（cards/{id}/image）ので、接頭辞を付けられない。
        そこで、テスト用のバケットの cards/ 以下をまとめて消す。

    前にも消す理由:
        前のテストが途中で止まって画像が残っていても、このテストに混ざらないようにする
        （DB を空にしてから始める tests/conftest.py の db_session と同じ考え方）。
    """
    settings = _storage_test_settings()
    ensure_bucket(settings=settings)
    _delete_storage_prefix(settings, CARD_IMAGE_PREFIX)
    try:
        yield settings
    finally:
        _delete_storage_prefix(settings, CARD_IMAGE_PREFIX)


@pytest.fixture
def audio_storage() -> Iterator[Settings]:
    """録音のテスト用に、テスト用のバケットを用意して conversations/ 以下を前後で空にする。

    image_storage と同じ仕組み（録音の API もキーを自分で決めるため、
    テストごとの接頭辞を付けられない）。消す範囲だけが違う。
    """
    settings = _storage_test_settings()
    ensure_bucket(settings=settings)
    _delete_storage_prefix(settings, CONVERSATION_AUDIO_PREFIX)
    try:
        yield settings
    finally:
        _delete_storage_prefix(settings, CONVERSATION_AUDIO_PREFIX)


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


# テスト用の Redis の DB 番号。開発中のジョブ（DB 0）を消さないため（docs/specs/jobs.md §9）
TEST_REDIS_DB = 15


def _job_test_settings() -> Settings:
    base = get_settings().redis_url.rsplit("/", 1)[0]
    return get_settings().model_copy(update={"redis_url": f"{base}/{TEST_REDIS_DB}"})


@pytest.fixture
def job_settings() -> Iterator[Settings]:
    """テスト用の Redis（DB 15）の設定。テストの前後で DB 15 を空にする。

    DB のロールバックと同じく「テストの後に何も残さない」ための仕組み。
    Redis にはロールバックが無いので、テスト専用の DB 番号を丸ごと空にする。
    flushdb は「今つないでいる DB 番号だけ」を空にする命令で、DB 0 には影響しない。
    """
    settings = _job_test_settings()
    redis = get_redis(settings)
    # 万一の取り違えで開発用の DB を消さないよう、DB 番号を確かめてから空にする
    assert redis.connection_pool.connection_kwargs.get("db") == TEST_REDIS_DB
    redis.flushdb()
    try:
        yield settings
    finally:
        redis.flushdb()


@pytest.fixture
def logged_in_user(client: TestClient) -> LoggedInUser:
    """登録してログイン済みのユーザー（名刺のテストの「自分」）。"""
    return log_in_new_user(client, "owner@example.com")


@pytest.fixture
def auth_client(client: TestClient, logged_in_user: LoggedInUser) -> TestClient:
    """logged_in_user としてログインした状態のクライアント。

    名刺の API はすべてログインが必要なので（docs/specs/cards.md CARD-44）、
    名刺のテストはこちらを使う。すべてのリクエストに Authorization ヘッダーが付く。

    中身は client フィクスチャと同じオブジェクトで、既定のヘッダーを足しているだけ。
    そのため、同じテストで client と auth_client の両方を受け取ると、
    client もログイン済みになる。未ログインを確かめたいテストでは、
    リクエストごとに headers={"Authorization": ""} のように上書きするか、
    auth_client を受け取らないこと。
    """
    client.headers.update(logged_in_user.headers)
    return client
