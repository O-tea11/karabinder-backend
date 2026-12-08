"""認証に関する設定値の検証（仕様書 docs/specs/auth.md §7、T-15）。

Settings(_env_file=None, ...) としている理由:
    手元の .env の内容にテストの結果が左右されないようにするため。
    _env_file は pydantic-settings が用意している「読む .env を差し替える」引数。
"""

import pytest
from pydantic import ValidationError

from app.core.config import DEFAULT_JWT_SECRET_KEY, Settings

STRONG_KEY = "x" * 32


def test_local_can_use_default_secret_key() -> None:
    """ローカル開発では、秘密鍵を用意しなくても起動できる。"""
    settings = Settings(_env_file=None, environment="local")  # type: ignore[call-arg]

    assert settings.jwt_secret_key == DEFAULT_JWT_SECRET_KEY
    assert settings.access_token_expire_minutes == 60 * 24 * 7


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_non_local_rejects_default_secret_key(environment: str) -> None:
    """AUTH-18: local 以外で既定の鍵のままなら、起動時（設定の生成時）に止まる。"""
    with pytest.raises(ValidationError, match="JWT_SECRET_KEY"):
        Settings(_env_file=None, environment=environment)  # type: ignore[call-arg]


@pytest.mark.parametrize("environment", ["local", "production"])
def test_rejects_short_secret_key(environment: str) -> None:
    """AUTH-18: 32 文字未満の鍵は、どの環境でも拒否する。"""
    with pytest.raises(ValidationError):
        Settings(  # type: ignore[call-arg]
            _env_file=None, environment=environment, jwt_secret_key="x" * 31
        )


def test_non_local_accepts_strong_secret_key() -> None:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        environment="production",
        jwt_secret_key=STRONG_KEY,
        # local 以外ではストレージの鍵も既定値を使えない（docs/specs/storage.md STG-03）
        storage_secret_key="storage-secret-for-test",
    )

    assert settings.jwt_secret_key == STRONG_KEY


@pytest.mark.parametrize("minutes", [0, 43201])
def test_rejects_out_of_range_expire_minutes(minutes: int) -> None:
    """有効期限は 1 分以上 30 日（43200 分）以下。"""
    with pytest.raises(ValidationError):
        Settings(  # type: ignore[call-arg]
            _env_file=None, access_token_expire_minutes=minutes
        )


def test_empty_value_in_env_falls_back_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """.env.example をコピーしただけの「JWT_SECRET_KEY=」（空）でもローカルで起動できる。"""
    monkeypatch.setenv("JWT_SECRET_KEY", "")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.jwt_secret_key == DEFAULT_JWT_SECRET_KEY
