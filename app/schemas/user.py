"""ユーザーの入出力スキーマ。仕様は docs/specs/auth.md §4・§5.4。"""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.core.security import PASSWORD_MAX_LENGTH, PASSWORD_MIN_LENGTH

EMAIL_MAX_LENGTH = 255


def normalize_email(email: str) -> str:
    """メールアドレスを正規化する（前後の空白を除き、全体を小文字にする）。

    登録とログインの両方でこの関数を通す（AUTH-05）。
    片方だけで正規化すると、「Taro@Example.com で登録したのに、
    同じ文字列でログインできない」といった食い違いが起きる。

    本来、@ より前（ローカル部）の大文字小文字を区別するかはメールサーバーしだいだが、
    実際に区別するサーバーはほとんど無い。利用者が大文字小文字を覚えていなくても
    ログインできることを優先する（docs/06-auth.md §8）。
    """
    return email.strip().lower()


class UserCreate(BaseModel):
    """POST /auth/register の入力。"""

    email: EmailStr = Field(description="ログインに使うメールアドレス。小文字にそろえて保存される")
    # min_length / max_length は文字数（Unicode のコードポイント数）で数える
    password: str = Field(
        min_length=PASSWORD_MIN_LENGTH,
        max_length=PASSWORD_MAX_LENGTH,
        description=f"{PASSWORD_MIN_LENGTH}〜{PASSWORD_MAX_LENGTH} 文字。文字の種類に制限はない",
    )

    @field_validator("email", mode="before")
    @classmethod
    def _normalize_email(cls, value: Any) -> Any:
        """形式の検証（EmailStr）の前に、空白を除いて小文字にする。

        mode="before" にする理由:
            前後に空白がある " taro@example.com " は、そのままでは EmailStr の
            検証で不正な形式として弾かれる。検証の前に正規化しておく。
        文字列以外が来た場合は何もせず、後の型の検証に 422 を出させる。
        """
        return normalize_email(value) if isinstance(value, str) else value

    @field_validator("email")
    @classmethod
    def _check_email_length(cls, value: str) -> str:
        """DB の列（VARCHAR(255)）に収まる長さかを確かめる。

        EmailStr には max_length を指定できないため、検証の後に確かめる。
        ここで弾かないと、DB への INSERT で失敗して 500 になってしまう。
        """
        if len(value) > EMAIL_MAX_LENGTH:
            raise ValueError(f"メールアドレスは {EMAIL_MAX_LENGTH} 文字以内にしてください")
        return value


class UserRead(BaseModel):
    """ユーザー情報の出力。

    hashed_password をここに書かないことで、どの API からもハッシュが返らないことを
    保証する（AUTH-14）。models と schemas を分けている理由そのもの。
    """

    # from_attributes=True にすると、SQLAlchemy のモデル（User）から
    # UserRead.model_validate(user) で属性を読み取って作れる
    model_config = ConfigDict(from_attributes=True)

    id: int = Field(description="ユーザー ID")
    email: str = Field(description="正規化済み（小文字）のメールアドレス")
    created_at: datetime = Field(description="登録日時（タイムゾーン付き）")
