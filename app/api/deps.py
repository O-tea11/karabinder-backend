"""エンドポイントで共通に使う依存関係。

| 名前 | 役割 |
|---|---|
| oauth2_scheme | Authorization: Bearer ヘッダーからトークンを取り出す |
| get_current_user | トークンを検証し、ログイン中のユーザーを返す |
| CurrentUser | `user: CurrentUser` と引数に書くだけでログイン必須にする型の別名 |
| get_job_queue / JobQueue | ジョブキュー（RQ の Queue）。テストで差し替えられるよう依存関係にする |
| get_storage_settings / StorageSettings | ストレージの設定。テストで差し替えられるようにする |

トークンの検証はここ 1 か所だけに書く（AUTH-17）。
各エンドポイントで個別に書くと、どこかで書き忘れたときに
そのエンドポイントだけ誰でも使えてしまう。仕組みは docs/06-auth.md §6。
"""

from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from rq import Queue

from app.core.config import Settings, get_settings
from app.core.security import InvalidAccessTokenError, decode_access_token
from app.crud import user as user_crud
from app.db.session import DbSession
from app.models.user import User
from app.workers.queue import get_queue

# Authorization: Bearer <token> からトークンを取り出す依存関係。
#
# ヘッダーが無い、または Bearer で始まらない場合は、FastAPI が自動で
# 401 {"detail": "Not authenticated"} を返す（仕様書 §5.3）。
#
# tokenUrl はログインのエンドポイント。OpenAPI にセキュリティスキームとして登録され、
# /docs の Authorize ボタンがここにユーザー名とパスワードを送ってトークンを受け取る
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")

_CREDENTIALS_EXCEPTION = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="認証情報を確認できませんでした",
    # 401 には「どの方式で認証すればよいか」を示すヘッダーを付ける（RFC 6750）
    headers={"WWW-Authenticate": "Bearer"},
)


def get_current_user(token: Annotated[str, Depends(oauth2_scheme)], db: DbSession) -> User:
    """アクセストークンを検証し、ログイン中のユーザーを返す。

    依存関係の連鎖:
        oauth2_scheme（ヘッダーからトークンを取り出す）と get_db（DB セッション）に
        依存している。FastAPI はそれらを先に解決してから、この関数を呼ぶ。

    次のどれに当てはまっても、同じ 401 を返す（失敗の理由を区別しない。AUTH-13）。
        - 署名・期限・クレームの検証に失敗した
        - トークンのユーザーが存在しない（削除された など）
    """
    try:
        user_id = decode_access_token(token)
    except InvalidAccessTokenError:
        raise _CREDENTIALS_EXCEPTION from None

    user = user_crud.get_user(db, user_id)
    if user is None:
        raise _CREDENTIALS_EXCEPTION
    return user


# エンドポイントの引数で使う型の別名。
#   def read_me(user: CurrentUser) -> ...:
# と書くだけで、トークンの検証とユーザーの取得が行われ、失敗すれば 401 になる
CurrentUser = Annotated[User, Depends(get_current_user)]


def get_job_queue() -> Queue:
    """ジョブキューを返す依存関係（JOB-12）。

    route で get_queue() を直接呼ばずに依存関係にする理由:
        テストで app.dependency_overrides[get_job_queue] を差し替えるだけで、
        テスト用の Redis（DB 15）や、つながらない Redis に切り替えられる（get_db と同じ考え方）。
    """
    return get_queue()


JobQueue = Annotated[Queue, Depends(get_job_queue)]


def get_storage_settings() -> Settings:
    """名刺画像を置くストレージの設定を返す依存関係（docs/specs/card-image.md IMG-14）。

    app/core/storage.py の関数は settings を引数で受け取れるので、route は
    この依存関係で受け取った設定を渡す。テストでは
    app.dependency_overrides[get_storage_settings] を差し替えるだけで、
    テスト用のバケットや、つながらない接続先に切り替えられる（get_job_queue と同じ考え方）。
    """
    return get_settings()


StorageSettings = Annotated[Settings, Depends(get_storage_settings)]
