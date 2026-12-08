"""ユーザー登録とログイン（/auth）。仕様は docs/specs/auth.md §5.1・§5.2。"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.security import OAuth2PasswordRequestForm

from app.core.config import get_settings
from app.core.security import create_access_token
from app.crud import user as user_crud
from app.db.session import DbSession
from app.schemas.auth import Token
from app.schemas.user import UserCreate, UserRead

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    responses={status.HTTP_409_CONFLICT: {"description": "メールアドレスが登録済み"}},
)
def register(user_in: UserCreate, db: DbSession) -> UserRead:
    """ユーザーを登録する。

    登録してもアクセストークンは返さない（AUTH-08）。続けて POST /auth/login を呼ぶ。
    登録とログインを分けておくと、将来「メールアドレスの確認が済むまでログインさせない」
    といった手順を間に挟みやすい。
    """
    try:
        user = user_crud.create_user(db, email=user_in.email, password=user_in.password)
    except user_crud.EmailAlreadyRegisteredError:
        # 登録済みかどうかは伝える（使い勝手を優先したトレードオフ。docs/05-auth.md §7.3）
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="このメールアドレスは既に登録されています",
        ) from None
    return UserRead.model_validate(user)


@router.post(
    "/login",
    responses={status.HTTP_401_UNAUTHORIZED: {"description": "メールアドレスかパスワードが違う"}},
)
def login(
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    db: DbSession,
    response: Response,
) -> Token:
    """メールアドレスとパスワードでログインし、アクセストークンを返す。

    入力は OAuth2 のフォーム形式（application/x-www-form-urlencoded）。
    **username にはメールアドレスを入れる**（OAuth2 の規格で名前が username と決まっているため）。
    形式を選んだ理由は docs/05-auth.md §5。

    OAuth2PasswordRequestForm を Depends() で受け取ると、FastAPI がフォームから
    username と password（と任意の grant_type・scope など）を読み取って渡してくれる。
    """
    user = user_crud.authenticate_user(db, email=form.username, password=form.password)
    if user is None:
        # ユーザーがいない場合もパスワードが違う場合も、まったく同じ応答にする（AUTH-10）
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="メールアドレスまたはパスワードが正しくありません",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # トークンを含むレスポンスを、途中のキャッシュに残させない（AUTH-12、RFC 6749 §5.1）
    response.headers["Cache-Control"] = "no-store"
    return Token(
        access_token=create_access_token(user.id),
        token_type="bearer",
        expires_in=get_settings().access_token_expire_minutes * 60,
    )
