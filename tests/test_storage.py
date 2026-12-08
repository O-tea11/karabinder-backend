"""オブジェクトストレージ（app/core/storage.py）のテスト。

仕様書 docs/specs/storage.md §7 の受け入れ条件（T-01〜T-08）に対応する。

本物の RustFS に接続する（docker compose up -d が必要）。
テスト専用のバケットを使い、置いたオブジェクトはテストの後に消す（conftest.py の storage）。
"""

import pytest
from botocore.exceptions import EndpointConnectionError
from pydantic import ValidationError

from app.core.config import DEFAULT_STORAGE_SECRET_KEY, Settings
from app.core.storage import (
    ObjectNotFoundError,
    StoredObject,
    delete_object,
    ensure_bucket,
    get_client,
    get_object,
    put_object,
)
from tests.conftest import StorageTestContext


def test_put_and_get_object(storage: StorageTestContext) -> None:
    """T-01: 置いたオブジェクトを取り出すと、バイト列と Content-Type が一致する。"""
    key = storage.key("cards/1/image.jpg")

    put_object(key, b"\xff\xd8\xff fake jpeg", content_type="image/jpeg", settings=storage.settings)

    stored = get_object(key, settings=storage.settings)
    assert stored == StoredObject(data=b"\xff\xd8\xff fake jpeg", content_type="image/jpeg")


def test_put_object_overwrites(storage: StorageTestContext) -> None:
    """T-02: 同じキーに置くと上書きされる（撮り直しを想定）。"""
    key = storage.key("cards/1/image.jpg")
    put_object(key, b"first", content_type="image/jpeg", settings=storage.settings)

    put_object(key, b"second", content_type="image/png", settings=storage.settings)

    assert get_object(key, settings=storage.settings) == StoredObject(
        data=b"second", content_type="image/png"
    )


def test_get_missing_object(storage: StorageTestContext) -> None:
    """T-03: 無いキーは ObjectNotFoundError。"""
    with pytest.raises(ObjectNotFoundError):
        get_object(storage.key("missing.jpg"), settings=storage.settings)


def test_delete_object(storage: StorageTestContext) -> None:
    """T-04: 消した後は取り出せない。無いキーを消してもエラーにならない。"""
    key = storage.key("to-delete.txt")
    put_object(key, b"bye", content_type="text/plain", settings=storage.settings)

    delete_object(key, settings=storage.settings)
    delete_object(key, settings=storage.settings)

    with pytest.raises(ObjectNotFoundError):
        get_object(key, settings=storage.settings)


def test_ensure_bucket_is_idempotent(storage: StorageTestContext) -> None:
    """T-05: 何度呼んでもエラーにならず、バケットが存在する。"""
    ensure_bucket(settings=storage.settings)
    ensure_bucket(settings=storage.settings)

    get_client(storage.settings).head_bucket(Bucket=storage.settings.storage_bucket)


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("名刺/山田 太郎.jpg", b"japanese key"),
        ("a/b/c/d/e.txt", b"nested"),
        ("empty.bin", b""),
    ],
)
def test_various_keys_and_data(storage: StorageTestContext, name: str, data: bytes) -> None:
    """T-06: 日本語・空白・/ を含むキーと、空のバイト列も扱える。"""
    key = storage.key(name)

    put_object(key, data, content_type="application/octet-stream", settings=storage.settings)

    assert get_object(key, settings=storage.settings).data == data


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_non_local_rejects_default_storage_secret(environment: str) -> None:
    """T-07: local 以外で既定のシークレットキーのままなら、設定の検証で止まる。"""
    with pytest.raises(ValidationError, match="STORAGE_SECRET_KEY"):
        Settings(  # type: ignore[call-arg]
            _env_file=None, environment=environment, jwt_secret_key="x" * 32
        )


def test_empty_storage_secret_falls_back_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """T-07: .env.example をコピーしただけの空の値でも、ローカルの既定値が使われる。"""
    monkeypatch.setenv("STORAGE_SECRET_KEY", "")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.storage_secret_key == DEFAULT_STORAGE_SECRET_KEY


def test_unreachable_storage_is_not_object_not_found() -> None:
    """T-08: つながらないときは ObjectNotFoundError ではなく、接続のエラーになる。

    「ストレージが落ちているのに『画像が無い』と扱ってしまう」ことを防ぐ（STG-09）。
    """
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None, storage_endpoint_url="http://127.0.0.1:9"
    )

    with pytest.raises(EndpointConnectionError):
        get_object("any-key", settings=settings)
