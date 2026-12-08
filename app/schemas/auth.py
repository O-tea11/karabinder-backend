"""ログインの出力スキーマ。仕様は docs/specs/auth.md §5.2。

ログインの入力は FastAPI の OAuth2PasswordRequestForm（フォーム形式）を使うため、
ここでは出力だけを定義する。
"""

from typing import Literal

from pydantic import BaseModel, Field


class Token(BaseModel):
    """POST /auth/login の出力。

    フィールド名は OAuth2 の規格（RFC 6749 §5.1）に合わせている。
    規格どおりの名前にしておくと、/docs の Authorize ボタンや
    OAuth2 に対応したクライアントのライブラリがそのまま読める。
    """

    access_token: str = Field(description="アクセストークン（JWT）。Authorization: Bearer で送る")
    token_type: Literal["bearer"] = Field(description="常に 'bearer'")
    expires_in: int = Field(description="アクセストークンの有効期間（秒）")
