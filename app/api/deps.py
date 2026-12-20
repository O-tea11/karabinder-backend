"""エンドポイントで共通に使う依存関係。

| 名前 | 役割 |
|---|---|
| oauth2_scheme | Authorization: Bearer ヘッダーからトークンを取り出す |
| get_current_user | トークンを検証し、ログイン中のユーザーを返す |
| CurrentUser | `user: CurrentUser` と引数に書くだけでログイン必須にする型の別名 |
| get_owned_card | URL の card_id から「ログイン中のユーザーの名刺」を取得し、無ければ 404 |
| OwnedCard | `card: OwnedCard` と引数に書くだけで上記を行う型の別名 |
| get_owned_conversation | 同じことを会話記録について行う（持ち主は名刺をたどる） |
| OwnedConversation | `conversation: OwnedConversation` と書くだけで上記を行う型の別名 |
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
from app.crud import card as crud_card
from app.crud import conversation as crud_conversation
from app.crud import user as user_crud
from app.db.session import DbSession
from app.models.card import Card
from app.models.conversation import Conversation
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


def card_not_found(card_id: int) -> HTTPException:
    """「名刺が見つからない」の 404 を組み立てる。

    1 か所にまとめている理由:
        名刺・会話記録・メモのどのエンドポイントでも同じ 404 を返す。
        文面がファイルごとにばらつくと、フロントが「どのエンドポイントから
        来た 404 か」で表示を分けたくなってしまう。

        他人の名刺でも、存在しない名刺と同じ文面にする
        （存在自体を知らせない。docs/specs/cards.md CARD-47）。

    raise ではなく return にしている理由:
        呼び出し側に `raise card_not_found(id)` と書かせることで、
        「ここで処理が終わる」ことがその行から読み取れる。
    """
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"名刺が見つかりません (id={card_id})",
    )


def person_not_found(person_id: int) -> HTTPException:
    """「人物が見つからない」の 404 を組み立てる（PSN-24）。

    card_not_found と同じ形にしている理由:
        人物の履歴（GET /people/{person_id}）と所属の変更
        （PATCH /cards/{card_id}/person）の両方から返す。
        他のユーザーの人物でも、存在しない人物と同じ文面にする
        （存在自体を知らせない。CARD-47 と同じ方針）。
    """
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"人物が見つかりません (id={person_id})",
    )


def get_owned_card(card_id: int, user: CurrentUser, db: DbSession) -> Card:
    """URL の card_id に対応する「ログイン中のユーザーの名刺」を返す。

    何を解決しているか:
        「名刺を取得して、無ければ 404」という処理が、名刺・会話記録・メモの
        route に合わせて 7 か所あった。依存関係にすると、route は
        `card: OwnedCard` と書くだけで済み、確認の書き忘れが起きない。

    持ち主の確認を SQL の条件で行う理由:
        crud_card.get_card は owner_id を必須のキーワード引数で受け取り、
        条件に入れる（docs/specs/cards.md CARD-50）。
        取得してから持ち主を比べる形にすると、比較を書き忘れたときに
        他人の名刺を返してしまう。

    404 にする理由:
        他人の名刺で 403 を返すと「その id の名刺は存在する」ことが
        分かってしまう（CARD-47）。存在しない場合と同じ 404 にする。

    card_id を引数に書くと何が起きるか:
        FastAPI は依存関係の引数も「どこから来る値か」を解決する。
        `card_id: int` はパスに `{card_id}` を持つエンドポイントの
        パスパラメータとして扱われるので、route 側で受け取らなくてよい。

    OpenAPI について:
        依存関係が投げる 404 は、route の型注釈に現れないため自動では
        仕様に載らない。各エンドポイントで responses={404: ...} を
        書く必要がある（これまでと同じ。docs/05-phase3-cards-crud.md 6.4）。
    """
    card = crud_card.get_card(db, card_id, owner_id=user.id)
    if card is None:
        raise card_not_found(card_id)
    return card


# エンドポイントの引数で使う型の別名。
#   def create_note(card: OwnedCard, ...) -> ...:
# と書くだけで、ログインの確認・名刺の取得・持ち主の確認・404 が行われる。
OwnedCard = Annotated[Card, Depends(get_owned_card)]


def conversation_not_found(conversation_id: int) -> HTTPException:
    """「会話記録が見つからない」の 404 を組み立てる。

    名刺（card_not_found）と同じ理由で 1 か所にまとめている。
    他人の会話記録でも、存在しない場合と同じ文面にする（CONV-13）。
    """
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"会話記録が見つかりません (id={conversation_id})",
    )


def get_owned_conversation(conversation_id: int, user: CurrentUser, db: DbSession) -> Conversation:
    """URL の conversation_id に対応する「ログイン中のユーザーの会話記録」を返す。

    名刺の get_owned_card と同じ役割（Issue #53）。
    会話記録は持ち主を持たないため、crud 側で cards と JOIN して
    「その名刺の持ち主がこのユーザーか」を確かめる（CONV-13）。

    1 件取得・編集・削除・録音の保存・録音の取得の 5 か所で使う。
    引数に書いた時点で確認が済むので、書き忘れが起きない。
    """
    conversation = crud_conversation.get_conversation(db, conversation_id, owner_id=user.id)
    if conversation is None:
        raise conversation_not_found(conversation_id)
    return conversation


# エンドポイントの引数で使う型の別名。
#   def get_conversation(conversation: OwnedConversation) -> ...:
OwnedConversation = Annotated[Conversation, Depends(get_owned_conversation)]
