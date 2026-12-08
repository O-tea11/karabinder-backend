"""パスワードのハッシュ化とアクセストークン（app/core/security.py）の単体テスト。

仕様書 docs/specs/auth.md §6。API を通したテストは test_auth.py にある。
ここでは HTTP を通さず、関数を直接呼んで細かい場合分けを確かめる。
"""

import base64
import json
import time
from typing import Any

import jwt
import pytest

from app.core.config import Settings
from app.core.security import (
    InvalidAccessTokenError,
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)

SETTINGS = Settings(_env_file=None)  # type: ignore[call-arg]


def _b64(data: dict[str, Any]) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _encode(payload: dict[str, Any], key: str = SETTINGS.jwt_secret_key) -> str:
    return jwt.encode(payload, key, algorithm="HS256")


# ---------------------------------------------------------------- パスワード


def test_hash_password_uses_argon2id_and_random_salt() -> None:
    """§6.1: Argon2id の PHC 文字列になり、同じパスワードでもソルトで結果が変わる。"""
    first = hash_password("correct horse battery staple")
    second = hash_password("correct horse battery staple")

    assert first.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
    assert first != second
    assert "correct horse" not in first


def test_verify_password() -> None:
    hashed = hash_password("correct horse battery staple")

    assert verify_password("correct horse battery staple", hashed) is True
    assert verify_password("wrong password", hashed) is False


# ---------------------------------------------------------------- トークン


def test_access_token_round_trip() -> None:
    token = create_access_token(42, settings=SETTINGS)

    assert decode_access_token(token, settings=SETTINGS) == 42


def test_access_token_claims() -> None:
    """§6.2 / AUTH-16: クレームは sub・iat・exp だけで、exp - iat が設定どおり。"""
    token = create_access_token(42, settings=SETTINGS)

    header = jwt.get_unverified_header(token)
    payload = jwt.decode(token, options={"verify_signature": False})

    assert header == {"alg": "HS256", "typ": "JWT"}
    assert set(payload) == {"sub", "iat", "exp"}
    assert payload["sub"] == "42"
    assert payload["exp"] - payload["iat"] == SETTINGS.access_token_expire_minutes * 60
    assert abs(payload["iat"] - time.time()) < 10


def _valid_claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {"sub": "42", "iat": now, "exp": now + 600}
    claims.update(overrides)
    return {k: v for k, v in claims.items() if v is not None}


@pytest.mark.parametrize(
    ("label", "token"),
    [
        ("期限切れ", _encode(_valid_claims(iat=int(time.time()) - 600, exp=int(time.time()) - 1))),
        ("署名の鍵が違う", _encode(_valid_claims(), key="y" * 32)),
        ("alg: none", f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(_valid_claims())}."),
        ("sub が無い", _encode(_valid_claims(sub=None))),
        ("iat が無い", _encode(_valid_claims(iat=None))),
        ("exp が無い", _encode(_valid_claims(exp=None))),
        ("sub が整数でない", _encode(_valid_claims(sub="abc"))),
        ("sub が 0", _encode(_valid_claims(sub="0"))),
        ("sub が負の数", _encode(_valid_claims(sub="-1"))),
        ("sub が全角数字", _encode(_valid_claims(sub="４２"))),
        ("JWT の形をしていない", "not-a-jwt"),
    ],
)
def test_decode_rejects_invalid_tokens(label: str, token: str) -> None:
    """§6.2 の検証手順のどれかに失敗したら、InvalidAccessTokenError になる。"""
    with pytest.raises(InvalidAccessTokenError):
        decode_access_token(token, settings=SETTINGS)


def test_decode_rejects_hs512_even_with_correct_key() -> None:
    """受け入れるアルゴリズムは HS256 だけ（鍵が正しくても他の方式は拒否する）。"""
    # HS512 は 64 バイト以上の鍵が推奨されるので、警告が出ないよう長い鍵の設定を使う
    settings = Settings(_env_file=None, jwt_secret_key="k" * 64)  # type: ignore[call-arg]
    token = jwt.encode(_valid_claims(), settings.jwt_secret_key, algorithm="HS512")

    with pytest.raises(InvalidAccessTokenError):
        decode_access_token(token, settings=settings)
