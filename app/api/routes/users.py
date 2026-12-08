"""ユーザー（/users）。仕様は docs/specs/auth.md §5.3。"""

from fastapi import APIRouter

from app.api.deps import CurrentUser
from app.schemas.user import UserRead

router = APIRouter(prefix="/users", tags=["users"])


@router.get("/me")
def read_me(user: CurrentUser) -> UserRead:
    """ログイン中のユーザーの情報を返す。

    引数に `user: CurrentUser` と書くだけでログイン必須になる（app/api/deps.py）。
    トークンが無い・不正な場合は、この関数が呼ばれる前に 401 になる。

    用途:
        - get_current_user が正しく動くことの確認
        - フロントで「保存してあるトークンがまだ有効か」を起動時に確かめる
    """
    return UserRead.model_validate(user)
