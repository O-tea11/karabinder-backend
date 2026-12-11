"""会話記録（conversations）のエンドポイント。

パスの形:
    追加・一覧は名刺の下に置く     POST / GET  /cards/{card_id}/conversations
    編集・削除は会話記録を直接指す  PATCH / DELETE  /conversations/{conversation_id}

追加・一覧を名刺の下に置く理由:
    「どの名刺の会話記録か」が必ず要る操作なので、URL に出す。
    POST /conversations に card_id を本文で送る形にすると、
    URL だけでは何に対する操作か分からず、権限の確認も本文を読むまで
    決まらない。

編集・削除を名刺の下に置かない理由:
    会話記録の id は全体で一意なので、card_id は要らない。
    /cards/{card_id}/conversations/{conversation_id} にすると、
    URL の 2 つの id が食い違う場合（他人の名刺の id を書く、
    無関係な名刺の id を書く）の扱いを決めなければならなくなる。

すべてログイン必須:
    引数の `user: CurrentUser` がトークンを検証する（app/api/deps.py）。
    会話記録は持ち主を持たないため、名刺をたどって
    「ログイン中のユーザーのものか」を確かめる（docs/specs/conversations.md 第 5 章）。
"""

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, HTTPException, Response, UploadFile, status
from sqlalchemy.orm.exc import StaleDataError

from app.api.deps import (
    OwnedCard,
    OwnedConversation,
    StorageSettings,
    conversation_not_found,
)
from app.core import storage
from app.core.conversation_audio import (
    MAX_AUDIO_BYTES,
    conversation_audio_key,
    detect_audio_type,
)
from app.crud import conversation as crud_conversation
from app.db.session import DbSession
from app.schemas.conversation import (
    ConversationCreate,
    ConversationRead,
    ConversationSummaryRead,
    ConversationUpdate,
)

router = APIRouter(tags=["conversations"])

# ストレージに接続できない・設定が誤っているときの 503。
# 例外の 2 系統の違いは app/api/routes/cards.py と同じ（docs/07-storage.md §6）
_STORAGE_ERRORS = (BotoCoreError, ClientError)


def _storage_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="録音の保存先に接続できません",
    )


# 404 の説明は 2 本ずつ同じものを使うので、変数にまとめる。
#
# 型注釈を明示している理由:
#   注釈が無いと mypy は dict[int, dict[str, str]] と推論するが、
#   FastAPI が求めるのは dict[int | str, dict[str, Any]]。
#   dict は「中身の型を書き換えられる」ため、より狭い型の dict を
#   渡すことは許されない（不変性）。注釈で求められる型を宣言しておく。
_CARD_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "指定した id の名刺が存在しない、または他のユーザーの名刺",
    },
}
_CONVERSATION_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "指定した id の会話記録が存在しない、または他のユーザーの会話記録",
    },
}


@router.post(
    "/cards/{card_id}/conversations",
    status_code=status.HTTP_201_CREATED,
    responses=_CARD_NOT_FOUND,
)
def create_conversation(
    card: OwnedCard,
    payload: ConversationCreate,
    db: DbSession,
) -> ConversationRead:
    """名刺に会話記録を追加する。

    card: OwnedCard について:
        ログインの確認・名刺の取得・持ち主の確認・404 を、
        依存関係（app/api/deps.py の get_owned_card）が行う。
        確認せずに INSERT すると他人の名刺に書き込めてしまうが
        （外部キーは「その名刺があるか」しか見ない）、
        引数に書いた時点で確認が済んでいるので、書き忘れが起きない。

        存在しない名刺・他人の名刺のどちらも 404 になる
        （403 にすると「その id の名刺は存在する」ことが分かってしまう。CARD-47）。
    """
    conversation = crud_conversation.create_conversation(db, payload, card_id=card.id)
    return ConversationRead.model_validate(conversation)


@router.get("/cards/{card_id}/conversations", responses=_CARD_NOT_FOUND)
def list_conversations(card: OwnedCard, db: DbSession) -> list[ConversationSummaryRead]:
    """名刺の会話記録を新しい順に取得する。文字起こしは含まない。

    0 件でも 404 にしない理由:
        「この名刺の会話記録の一覧」は名刺がある限り存在していて、
        その中身が空であるだけ。名刺そのものが無い場合だけ 404 にする
        （名刺の一覧と同じ考え方。CARD-20）。

    文字起こしを含めない理由:
        transcript は上限のない列で、1 時間の会話なら数万文字になる。
        一覧に含めると応答の大きさに上限が無くなる（実測で約 3.0 MB）。
        一覧で読むのは要約なので、全文は 1 件取得で返す
        （docs/10-phase4-conversations.md 3.1）。
    """
    conversations = crud_conversation.list_conversations(db, card_id=card.id)
    return [ConversationSummaryRead.model_validate(c) for c in conversations]


@router.get("/conversations/{conversation_id}", responses=_CONVERSATION_NOT_FOUND)
def get_conversation(conversation: OwnedConversation) -> ConversationRead:
    """会話記録を 1 件取得する。文字起こしの全文を含む。

    このエンドポイントがある理由:
        一覧と名刺の詳細は文字起こしを含まない（応答が大きくなるため）。
        「全文を見る」を押したときだけ、ここから取得する。

    パスに card_id を含めない理由:
        会話記録の id は全体で一意なので要らない。
        持ち主の確認は依存関係（app/api/deps.py の get_owned_conversation）が
        行い、crud 側で cards と JOIN して確かめる（CONV-13）。
    """
    return ConversationRead.model_validate(conversation)


@router.patch("/conversations/{conversation_id}", responses=_CONVERSATION_NOT_FOUND)
def update_conversation(
    conversation: OwnedConversation,
    payload: ConversationUpdate,
    db: DbSession,
) -> ConversationRead:
    """会話記録の一部を更新する。

    送った項目だけが変わる（PATCH の意味）。文字起こしや要約を
    後から埋める使い方を想定している。

    StaleDataError を 404 にする理由:
        取得してから UPDATE するまでの間に、他の人が同じ記録
        （または名刺）を削除した場合、UPDATE 文が 0 行に一致して
        SQLAlchemy が StaleDataError を投げる。
        そのままだと 500 になるが、利用者にとっては
        「無い記録を編集しようとした」なので 404 が正しい
        （名刺と同じ。docs/05-phase3-cards-crud.md 6.4）。
    """
    try:
        updated = crud_conversation.update_conversation(db, conversation, payload)
    except StaleDataError:
        db.rollback()
        raise conversation_not_found(conversation.id) from None

    return ConversationRead.model_validate(updated)


@router.delete(
    "/conversations/{conversation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_CONVERSATION_NOT_FOUND,
)
def delete_conversation(conversation: OwnedConversation, db: DbSession) -> None:
    """会話記録を削除する。

    204（本文なし）を返す理由と、確認した直後に行が消えていた場合の
    扱いは、名刺の削除と同じ（docs/05-phase3-cards-crud.md 6.1・6.4）。
    0 行に一致する DELETE で SQLAlchemy は例外を投げず警告を出すだけなので、
    その場合も 204 になる。
    """
    crud_conversation.delete_conversation(db, conversation)


@router.post(
    "/conversations/{conversation_id}/audio",
    responses={
        **_CONVERSATION_NOT_FOUND,
        status.HTTP_413_CONTENT_TOO_LARGE: {"description": "録音が上限（50 MB）を超える"},
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE: {"description": "m4a・mp3・WAV 以外"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "録音の保存先に接続できない"},
    },
)
def upload_conversation_audio(
    conversation: OwnedConversation,
    file: UploadFile,
    db: DbSession,
    storage_settings: StorageSettings,
) -> ConversationRead:
    """会話の録音をアップロードする。録り直しでは古い録音を置き換える。

    仕様は docs/specs/conversation-audio.md §4、理由は docs/13-conversation-audio.md。
    名刺画像のアップロード（POST /cards/{id}/image）と同じ作りにしてある。

    処理の順番（AUD-10）:
        持ち主の確認 → 大きさの確認 → 種類の確認 → ストレージに保存 → DB に記録。
        検証に失敗したら、ストレージにも DB にも何も書かない。
        保存してから DB に記録するのは、DB だけ先に書くと
        「録音が無いのに audio_url を返す会話記録」ができてしまうため。

    def（同期）で書いている理由:
        ファイルの読み出しも boto3 も同期の処理なので、async def にすると
        その間イベントループが止まる。def にすると FastAPI がスレッドで実行する。

    個人情報の扱い:
        録音には第三者（会話の相手）の声が入る。保存先は
        自分たちで用意したストレージ（ローカルは RustFS）だけで、
        この段階では外部の API に送らない。文字起こし（#25）で
        外部に送る実装を入れるときは、何をどこへ送るかを
        その PR で明記する。
    """
    # 上限 + 1 バイトまでしか読まない（AUD-08）。読めた長さが上限を超えていれば、
    # 全体を読まなくても「大きすぎる」と分かる
    data = file.file.read(MAX_AUDIO_BYTES + 1)
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="録音が大きすぎます（上限 50 MB）",
        )
    if not data:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="録音が空です",
        )

    # 種類はリクエストの Content-Type ではなく、中身の先頭で判定する（AUD-09）
    content_type = detect_audio_type(data)
    if content_type is None:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="m4a・mp3・WAV の音声だけを受け付けます",
        )

    key = conversation_audio_key(conversation.id)
    try:
        storage.put_object(key, data, content_type=content_type, settings=storage_settings)
    except _STORAGE_ERRORS:
        raise _storage_unavailable() from None

    updated = crud_conversation.set_conversation_audio_key(db, conversation, key)
    return ConversationRead.model_validate(updated)


@router.get(
    "/conversations/{conversation_id}/audio",
    response_class=Response,
    responses={
        status.HTTP_200_OK: {
            "content": {"audio/mp4": {}, "audio/mpeg": {}, "audio/wav": {}},
            "description": "録音のバイト列",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "会話記録が存在しない、他のユーザーの会話記録、または録音が無い",
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "録音の保存先に接続できない"},
    },
)
def get_conversation_audio(
    conversation: OwnedConversation, storage_settings: StorageSettings
) -> Response:
    """録音を返す。API がストレージから読んで中継する。

    中継する理由（署名付き URL にしない理由）は docs/11-card-image.md §3 と同じ。
    他の API と同じ Bearer トークンで、同じ持ち主の確認がそのまま使える。

    返すヘッダー:
        Cache-Control: private, no-cache（AUD-12）
            録音は第三者の声を含むので、共有キャッシュに置かせない。
            キーが録り直しで変わらないため、毎回サーバーに確かめさせる。
        X-Content-Type-Options: nosniff
            ブラウザに中身から種類を推測させない。

    Content-Disposition を付けていない理由:
        フロントは音声として再生する（ダウンロードさせるのではない）。
        ファイル名を決める必要がないので付けない。
    """
    no_audio = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="録音がありません")
    if conversation.audio_key is None:
        raise no_audio
    try:
        stored = storage.get_object(conversation.audio_key, settings=storage_settings)
    except storage.ObjectNotFoundError:
        # DB にキーがあるのにストレージに無い場合。利用者から見れば「録音が無い」
        raise no_audio from None
    except _STORAGE_ERRORS:
        raise _storage_unavailable() from None

    return Response(
        content=stored.data,
        media_type=stored.content_type,
        headers={
            "Cache-Control": "private, no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )
