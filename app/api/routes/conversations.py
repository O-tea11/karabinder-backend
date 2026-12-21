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

import logging
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Form, HTTPException, Response, UploadFile, status
from redis.exceptions import RedisError
from sqlalchemy.orm.exc import StaleDataError

from app.api.deps import (
    CurrentUser,
    JobQueue,
    OwnedCard,
    OwnedConversation,
    StorageSettings,
    card_not_found,
    conversation_not_found,
)
from app.api.idempotency import Idempotency, RequiredIdempotency
from app.core import storage
from app.core.conversation_audio import (
    MAX_AUDIO_BYTES,
    conversation_audio_key,
    conversation_recording_key,
    detect_audio_type,
)
from app.core.draft_message import draft_message
from app.core.embeddings import has_summary_text
from app.core.ollama import OllamaError
from app.crud import conversation as crud_conversation
from app.crud import participant as crud_participant
from app.crud import processing as crud_processing
from app.crud import recording as crud_recording
from app.crud.participant import CardVanishedError
from app.crud.recording import PositionTakenError
from app.db.session import DbSession
from app.models.card import Card
from app.models.conversation import Conversation
from app.models.processing_step import ProcessingStatus, ProcessingStepName
from app.schemas.conversation import (
    ConversationCreate,
    ConversationRead,
    ConversationStandaloneCreate,
    ConversationSummaryRead,
    ConversationUpdate,
    RecordingRead,
    with_card_context,
)
from app.schemas.draft_message import DraftMessageCreate, DraftMessageRead
from app.schemas.processing import ProcessingRead, StepRead
from app.schemas.processing_retry import ProcessingRetryCreate
from app.workers.queue import JOB_TIMEOUT_SECONDS, enqueue
from app.workers.tasks.classify import CLASSIFY_TIMEOUT_SECONDS, classify_conversation
from app.workers.tasks.embeddings import embed_conversation
from app.workers.tasks.pain_points import extract_pain_points
from app.workers.tasks.summarize import SUMMARIZE_TIMEOUT_SECONDS, summarize_conversation
from app.workers.tasks.transcribe import (
    TRANSCRIBE_TIMEOUT_SECONDS,
    transcribe_conversation,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["conversations"])


# ストレージに接続できないときの 503。
# 捕まえる例外の組は app/core/storage.py の CONNECTION_ERRORS を使う。
# 文面は資源ごとに変えるので、組み立てはここ（名刺画像は「画像の保存先」）。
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
    idempotency: Idempotency,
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
    # URL の名刺 1 枚を参加者にして作る（PART-38）。
    # 複数人をまとめて指定する作り方（POST /conversations）は #69 で足す
    conversation = crud_conversation.create_conversation(db, payload, card=card)
    # 同じ Idempotency-Key で送り直されたら、この会話を返す（#68）
    idempotency.complete(
        kind="conversation",
        resource_id=conversation.id,
        response_status=status.HTTP_201_CREATED,
    )
    return ConversationRead.model_validate(conversation)


@router.post(
    "/conversations",
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": (
                "participant_card_ids のいずれかの名刺が存在しない、または他のユーザーの名刺"
                "（会話は作らない）"
            ),
        },
    },
)
def create_standalone_conversation(
    payload: ConversationStandaloneCreate,
    user: CurrentUser,
    db: DbSession,
    idempotency: RequiredIdempotency,
) -> ConversationRead:
    """名刺にひもづけずに会話記録を作る（#69。REC-20）。

    名刺が要らない理由:
        名刺をもらえなかった相手との会話も残したい。仮の名刺や架空の氏名を
        作ると、名刺の一覧に「実在しない人」が並ぶ（REC-20 の提案より）。

    POST /cards/{card_id}/conversations を残す理由（REC-27）:
        名刺 1 枚だけが参加する会話は、そちらの方が送る項目が少ない。
        画面の作りを変えずに済むので、近道として残す。

    Idempotency-Key を必須にする理由（REC-21）:
        この API を使うのは新しいアプリだけなので、旧いアプリのために
        「キー無しでも受け付ける」necessity が無い。
        通信が切れたときに会話が 2 件できるのを、最初から防ぐ。

    中身が何も無い会話を 422 にする理由（REC-22）:
        参加名刺もメモも無い会話は、開いても何も無い。
        作れてしまうと、未割当の一覧に空の会話が並ぶ。
    """
    if not payload.has_content():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="参加する名刺かメモのどちらかを指定してください",
        )

    card_ids = set(payload.participant_card_ids)
    if card_ids:
        owned = crud_participant.owned_card_ids(db, card_ids, owner_id=user.id)
        missing = sorted(card_ids - owned)
        if missing:
            raise card_not_found(missing[0])

    try:
        conversation = crud_conversation.create_standalone_conversation(
            db, payload, owner_id=user.id
        )
    except CardVanishedError as error:
        # 持ち主を確かめたあとに、別の端末がその名刺を消していた（REC-23）。
        # どの名刺が消えたかは外部キー違反からは分からないので、確かめ直す
        vanished = sorted(
            card_ids - crud_participant.owned_card_ids(db, card_ids, owner_id=user.id)
        )
        raise card_not_found(vanished[0] if vanished else sorted(card_ids)[0]) from error
    idempotency.complete(
        kind="conversation",
        resource_id=conversation.id,
        response_status=status.HTTP_201_CREATED,
    )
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
    # この一覧は名刺の下（/cards/{card_id}/conversations）なので、
    # card_id をその名刺の ID にする（PART-36）
    return with_card_context(
        (ConversationSummaryRead.model_validate(c) for c in conversations), card.id
    )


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
    user: CurrentUser,
    db: DbSession,
    queue: JobQueue,
) -> ConversationRead:
    """会話記録の一部を更新する。

    送った項目だけが変わる（PATCH の意味）。文字起こしや要約を
    後から埋める使い方を想定している。

    メモを消すと中身が何も無くなる場合に 409 を返す理由（#69。REC-08）:
        参加者も録音も文字起こしも要約も無い会話からメモを消すと、
        開いても何も無い会話が未割当の一覧に残る。
        「消すより先に会話ごと削除してほしい」ので、409 で止める。

    StaleDataError を 404 にする理由:
        取得してから UPDATE するまでの間に、他の人が同じ記録
        （または名刺）を削除した場合、UPDATE 文が 0 行に一致して
        SQLAlchemy が StaleDataError を投げる。
        そのままだと 500 になるが、利用者にとっては
        「無い記録を編集しようとした」なので 404 が正しい
        （名刺と同じ。docs/05-phase3-cards-crud.md 6.4）。
    """
    # 書き換える前の要約。ベクトルを作り直すかどうかを決めるのに使う（EMB-10・EMB-11）
    # model_fields_set を見る理由:
    #   「note を省略した」と「note に null を送った」を区別する必要がある。
    #   省略ならメモは変わらないので、この判定は要らない（CONV-21）
    clearing_note = "note" in payload.model_fields_set and payload.note is None
    # この更新を適用したあとの値で判定する理由（セルフレビューで気づいた）:
    #   同じ PATCH で「文字起こしを足しながらメモを消す」ことができる。
    #   保存されている値だけを見ると、書き込んだあとには中身が残るのに
    #   409 で拒んでしまい、文字起こしも保存されない
    sent = payload.model_fields_set
    effective_transcript = payload.transcript if "transcript" in sent else conversation.transcript
    effective_summary = payload.summary if "summary" in sent else conversation.summary
    if (
        clearing_note
        and conversation.note is not None
        and not crud_conversation.has_content_without_note(
            db,
            conversation,
            transcript=effective_transcript,
            summary=effective_summary,
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="このメモを消すと会話に何も残りません（会話ごと削除してください）",
        )

    previous_summary = conversation.summary
    try:
        updated = crud_conversation.update_conversation(db, conversation, payload)
    except StaleDataError:
        db.rollback()
        raise conversation_not_found(conversation.id) from None

    # 要約が変わったら、ベクトルを作り直すジョブを積む（EMB-10）。
    # 古いベクトルは crud の側で消してある。
    #
    # 作り直す理由:
    #   利用者が要約を直すのは中身を正したいとき。検索がその修正を無視すると、
    #   「直したのに出てこない」「消した話で出てくる」ことになる（docs/22-embeddings.md §5）。
    #
    # 積めなかったときに 503 にしない理由（録音のアップロードと違う）:
    #   編集そのものは保存できている。503 を返すと「保存されなかった」と誤解させ、
    #   送り直しを促してしまう。ベクトルは NULL のまま残るので、
    #   `uv run python -m app.workers.tasks.embeddings --missing` で作り直せる
    if updated.summary != previous_summary and has_summary_text(updated.summary):
        try:
            enqueue(embed_conversation, updated.id, user_id=user.id, queue=queue)
        except RedisError:
            logger.exception("ベクトルのジョブを積めませんでした: conversation=%s", updated.id)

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
        status.HTTP_409_CONFLICT: {
            "description": "複数の録音を使う会話（recording_count が 1 以上）への単一録音の登録",
        },
        status.HTTP_413_CONTENT_TOO_LARGE: {"description": "録音が上限（50 MB）を超える"},
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE: {"description": "m4a・mp3・WAV 以外"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "録音の保存先、または文字起こしの受け付け（ジョブキュー）に接続できない",
        },
    },
)
def upload_conversation_audio(
    conversation: OwnedConversation,
    file: UploadFile,
    user: CurrentUser,
    db: DbSession,
    storage_settings: StorageSettings,
    queue: JobQueue,
    idempotency: Idempotency,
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

    queue: JobQueue で受け取る理由（JOB-12）:
        キューを依存関係で受け取ると、テストが dependency_overrides で
        テスト用の Redis（DB 15）に差し替えられる。
        route の中で get_queue() を呼ぶと、テストが開発用の DB 0 に
        ジョブを積んでしまう。

    user: CurrentUser を受け取っている理由:
        文字起こしのジョブに「誰が積んだか」を記録するため（JOB-03）。
        持ち主の確認は OwnedConversation が済ませているが、
        その中で解決した CurrentUser は FastAPI が使い回すので、
        ここで受け取っても問い合わせは増えない。

    個人情報の扱い:
        録音には第三者（会話の相手）の声が入る。保存先は
        自分たちで用意したストレージ（ローカルは RustFS）だけで、
        文字起こしも worker の中で行う（faster-whisper）。
        外部の API には音声もテキストも送らない（TRN-01）。
    """
    if conversation.recording_count > 0:
        # 新方式（複数の録音）の会話では、こちらを使わせない（REC-36）。
        # 上書きすると、recordings 側の録音と会話直下の録音が食い違う
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "この会話は複数の録音を使います"
                "（POST /conversations/{id}/recordings を使ってください）"
            ),
        )

    data = _read_audio_within_limit(file)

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
    except storage.CONNECTION_ERRORS:
        raise _storage_unavailable() from None

    updated = crud_conversation.set_conversation_audio_key(db, conversation, key)
    # 録り直しでは transcript と summary が空に戻る（AUD-04）ので、
    # 後ろの工程の記録も消す（#70。セルフレビューで気づいた）。
    # 残すと「中身が無いのに done」になり、画面からやり直せない
    crud_processing.delete_steps(
        db,
        updated.id,
        [
            ProcessingStepName.SUMMARY,
            ProcessingStepName.PAIN_POINTS,
            ProcessingStepName.CLASSIFICATION,
        ],
    )

    # 文字起こしのジョブを積む（TRN-02）。実行は worker が後で行う。
    #
    # ここで実行しない理由:
    #   10 分の音声で数分かかるので、リクエストの中で動かすと
    #   その間クライアントを待たせ、タイムアウトすれば結果も失われる。
    #
    # 積めなかったときに 503 にする理由:
    #   Redis が落ちていると、録音は保存されたのに文字起こしが
    #   永遠に行われない状態になる。それを 200 で返すと、
    #   利用者は「文字起こしを待っている」と思い込んでしまう。
    #   キーは会話記録ごとに決まっているので、同じ録音を送り直せば
    #   上書きして積み直せる（やり直しが安全）。
    # 受け付けを記録してからジョブを積む（#70。PROC-10）。
    # 先に積むと、ジョブが running を書こうとしたときに行がまだ無い
    attempt = crud_processing.mark_queued(db, updated.id, ProcessingStepName.TRANSCRIPTION)
    try:
        job = enqueue(
            transcribe_conversation,
            updated.id,
            user.id,
            attempt,
            user_id=user.id,
            timeout=TRANSCRIBE_TIMEOUT_SECONDS,
            queue=queue,
        )
    except RedisError:
        # 受け付けを記録したのに積めなかった（#70。セルフレビューで気づいた）。
        # queued のままにすると「誰も積んでいないのに待機中」になり、
        # 画面は待ち続けて再実行もできない（PROC-23 が避けたい状態そのもの）
        crud_processing.mark_status(
            db,
            updated.id,
            ProcessingStepName.TRANSCRIPTION,
            ProcessingStatus.FAILED,
            attempt=attempt,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="文字起こしの受け付けに失敗しました（送り直してください）",
        ) from None

    logger.info("文字起こしのジョブを積みました: job=%s / conversation=%s", job.id, updated.id)
    # 録音の保存とジョブの投入が済んでから記録する（#68。IDEM-11）。
    # 同じキーで送り直されても、音声を 2 回保存せず、ジョブも積み直さない
    idempotency.complete(
        kind="conversation", resource_id=updated.id, response_status=status.HTTP_200_OK
    )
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
    except storage.CONNECTION_ERRORS:
        raise _storage_unavailable() from None

    return Response(
        content=stored.data,
        media_type=stored.content_type,
        headers={
            "Cache-Control": "private, no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _recipient_card(conversation: Conversation, recipient_card_id: int | None) -> Card:
    """お礼メールの宛先にする名刺を返す（PART-39〜PART-42）。

    参加者が 1 人なら省略できる（PART-40）:
        選ぶ余地が無いので、毎回 recipient_card_id を送らせる意味がない。

    参加者が 2 人以上で省略されたら 422（PART-39）:
        「宛先を選んでいない」という入力の誤りなので、404 ではなく 422 にする。

    参加者が 0 人なら 409（PART-42）:
        入力の誤りではなく、会話の状態（未割当。PART-13）のせいで作れない。
        参加者を戻してから、やり直してもらう。
    """
    participants = conversation.participants
    if not participants:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="この会話には参加者がいません（参加者を戻してから作成してください）",
        )
    if recipient_card_id is None:
        if len(participants) > 1:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="参加者が複数いるので recipient_card_id を指定してください",
            )
        return participants[0]
    for card in participants:
        if card.id == recipient_card_id:
            return card
    # 参加していない名刺・他のユーザーの名刺・存在しない名刺は、すべて同じ 404 にする
    # （「その id の名刺は存在する」ことを知らせない。CARD-47 と同じ方針）
    raise card_not_found(recipient_card_id)


def _read_audio_within_limit(file: UploadFile) -> bytes:
    """録音を読み、大きさを確かめて返す（AUD-07・AUD-08・AUD-11）。

    単一の録音（POST /audio）と複数録音（POST /recordings）の両方から使う。
    同じ判定を 2 か所に書くと、片方だけ上限を直して食い違う。

    上限 + 1 バイトまでしか読まない理由（AUD-08）:
        読めた長さが上限を超えていれば、全体を読まなくても「大きすぎる」と分かる。
        巨大なファイルをメモリに載せない。
    """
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
    return data


def _enqueue_transcription_if_complete(
    db: DbSession, conversation: Conversation, *, user: CurrentUser, queue: JobQueue
) -> None:
    """予定の本数がそろっていれば、文字起こしのジョブを積む（#69。REC-39）。

    そろうまで待つ理由:
        文字起こしは位置の順につないで 1 つの原文にする。1 本目だけで始めると、
        あとから届いた分が原文に入らない（やり直しの仕組みは #70）。

    一度だけ積む理由:
        「届いた本数 == 予定の本数」になるのは、最後の 1 本を保存した
        リクエストだけ。2 本目を保存した側だけが積むので、重複しない。

    積めなかったときに 503 にする理由は単一の録音と同じ（AUD と TRN-02）。
        録音は保存できているので、同じ位置に送り直せば（上書きして）積み直せる。
    """
    if crud_recording.count_recordings(db, conversation.id) < conversation.recording_count:
        return
    attempt = crud_processing.mark_queued(db, conversation.id, ProcessingStepName.TRANSCRIPTION)
    try:
        job = enqueue(
            transcribe_conversation,
            conversation.id,
            user.id,
            attempt,
            user_id=user.id,
            timeout=TRANSCRIBE_TIMEOUT_SECONDS,
            queue=queue,
        )
    except RedisError:
        # 理由は単一録音の側と同じ（queued のまま残さない）
        crud_processing.mark_status(
            db,
            conversation.id,
            ProcessingStepName.TRANSCRIPTION,
            ProcessingStatus.FAILED,
            attempt=attempt,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="文字起こしの受け付けに失敗しました（送り直してください）",
        ) from None
    logger.info(
        "文字起こしのジョブを積みました（録音がそろいました）: job=%s / conversation=%s",
        job.id,
        conversation.id,
    )


@router.get(
    "/conversations/{conversation_id}/processing",
    responses=_CONVERSATION_NOT_FOUND,
)
def get_processing(conversation: OwnedConversation, db: DbSession) -> ProcessingRead:
    """会話ごとの AI 処理の進捗を返す（#70。PROC-20）。

    会話 ID から引ける形にした理由:
        ジョブの状態照会（GET /jobs/{job_id}）は、端末がジョブ ID を
        覚えている必要がある。アプリを再起動すると分からなくなり、
        RQ はジョブの情報を一定時間しか残さない。
        会話 ID から引ければ、いつでも「どこまで進んだか」を答えられる。

    状態を変えない理由（PROC-28）:
        端末は数秒おきに呼ぶ。取得のたびに何かを書き換えると、
        見ているだけで状態が進んでしまう。

    blocked と skipped を保存していない理由（PROC-04）:
        「前の工程の待ち」「対象外」は、他の場所（前の工程の状態・録音の有無・
        参加名刺の有無）から決まる。保存すると二重に持つことになり、
        どちらが正かを決める必要が出る。ここで組み立てる。
    """
    steps = crud_processing.build_processing_read(db, conversation)
    return ProcessingRead(
        conversation_id=conversation.id,
        steps={name: StepRead.model_validate(step) for name, step in steps.items()},
    )


# 工程ごとの「積むもの」（#70。PROC-30）。
#
# 辞書にしている理由:
#   route の中で if を 4 つ並べると、工程を足したときに書き換える場所が増える。
#   「工程 → ジョブと時間の上限」の対応をここにまとめておく。
_RETRY_JOBS: dict[ProcessingStepName, tuple[Callable[..., str], int]] = {
    ProcessingStepName.TRANSCRIPTION: (transcribe_conversation, TRANSCRIBE_TIMEOUT_SECONDS),
    ProcessingStepName.SUMMARY: (summarize_conversation, SUMMARIZE_TIMEOUT_SECONDS),
    # 課題の抽出は時間の上限を既定のままにする（PAIN-14）
    ProcessingStepName.PAIN_POINTS: (extract_pain_points, JOB_TIMEOUT_SECONDS),
    ProcessingStepName.CLASSIFICATION: (classify_conversation, CLASSIFY_TIMEOUT_SECONDS),
}


@router.post(
    "/conversations/{conversation_id}/processing/retry",
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        **_CONVERSATION_NOT_FOUND,
        status.HTTP_409_CONFLICT: {
            "description": (
                "expected_attempt が現在と違う、その工程が動いている・完了している、"
                "前の工程が終わっていない、または対象外（何も積まない）"
            ),
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "ジョブキューに接続できない（状態は failed のままで、送り直せる）",
        },
    },
)
def retry_processing(
    conversation: OwnedConversation,
    payload: ProcessingRetryCreate,
    user: CurrentUser,
    db: DbSession,
    queue: JobQueue,
    idempotency: RequiredIdempotency,
) -> ProcessingRead:
    """失敗した工程だけをやり直す（#70。PROC-30〜PROC-35）。

    202 を返す理由（PROC-31）:
        ここで行うのは「ジョブを積んだ」ところまで。結果が出るのは後なので、
        200（できた）ではなく 202（受け付けた）にする。
        できあがりは GET .../processing で確かめてもらう。

    failed のときだけ受け付ける理由（PROC-32）:
        queued・running は動いている最中で、積み直すと同じ工程が 2 つ走る。
        done はやり直す必要がない。blocked・skipped は材料が無いので、
        積んでも「材料がありません」で終わる。

    前の工程の結果を作り直さない理由（PROC-34）:
        要約だけが失敗したときに、録音や文字起こしまでやり直すと、
        数十分かかる処理を無駄に繰り返すことになる。
    """
    steps = crud_processing.build_processing_read(db, conversation)
    current = steps[payload.step.value]

    if current.attempt != payload.expected_attempt:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="この工程の試行番号が変わっています（状態を取得し直してください）",
        )
    if not current.retryable:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"この工程はいまやり直せません（状態: {current.status.value}）",
        )

    job_func, timeout = _RETRY_JOBS[payload.step]
    attempt = crud_processing.mark_queued(db, conversation.id, payload.step)
    try:
        job = enqueue(
            job_func,
            conversation.id,
            user.id,
            attempt,
            user_id=user.id,
            timeout=timeout,
            queue=queue,
        )
    except RedisError:
        # 積めなかったので failed に戻す（PROC-33）。queued のままにすると
        # 「誰も積んでいないのに待機中」になる（PROC-23）
        crud_processing.mark_status(
            db,
            conversation.id,
            payload.step,
            ProcessingStatus.FAILED,
            attempt=attempt,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="やり直しの受け付けに失敗しました（時間をおいて試してください）",
        ) from None

    logger.info(
        "工程をやり直します: job=%s / conversation=%s / step=%s / attempt=%s",
        job.id,
        conversation.id,
        payload.step.value,
        attempt,
    )
    # kind を "processing" にする理由（セルフレビューで気づいた）:
    #   再送に返すのはこのエンドポイントの応答（工程の状態）であって、
    #   会話そのものではない。"conversation" にすると、同じキーの再送で
    #   ConversationRead が返ってしまう
    idempotency.complete(
        kind="processing",
        resource_id=conversation.id,
        response_status=status.HTTP_202_ACCEPTED,
    )
    updated = crud_processing.build_processing_read(db, conversation)
    return ProcessingRead(
        conversation_id=conversation.id,
        steps={name: StepRead.model_validate(step) for name, step in updated.items()},
    )


@router.post(
    "/conversations/{conversation_id}/recordings",
    status_code=status.HTTP_201_CREATED,
    responses={
        **_CONVERSATION_NOT_FOUND,
        status.HTTP_409_CONFLICT: {
            "description": (
                "その位置にはもう録音がある（別のキーで送られた）、"
                "または旧方式の会話（recording_count が 0）への登録"
            ),
        },
        status.HTTP_413_CONTENT_TOO_LARGE: {"description": "録音が上限（50 MB）を超える"},
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE: {"description": "m4a・mp3・WAV 以外"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "録音の保存先、または文字起こしの受け付けに接続できない",
        },
    },
)
def upload_recording(
    conversation: OwnedConversation,
    file: UploadFile,
    user: CurrentUser,
    db: DbSession,
    storage_settings: StorageSettings,
    queue: JobQueue,
    idempotency: RequiredIdempotency,
    position: Annotated[
        int,
        Form(ge=1, description="何本目か（1 から、会話の recording_count まで）"),
    ],
) -> RecordingRead:
    """録音を 1 本保存する（#69。REC-30〜REC-35）。

    1 本ずつ受け取る理由（REC-10）:
        端末で結合させると、途中で通信が切れたときに全体を送り直すことになる。

    position を一緒に受け取る理由:
        到着の順番は当てにならない（2 本目が先に届くことがある）。
        再生と文字起こしは録音した順でなければ意味が通らない。

    処理の順番（AUD-10 と同じ）:
        持ち主の確認 → 会話の方式と位置の確認 → 大きさ → 形式 →
        ストレージに保存 → DB に記録 → そろっていれば文字起こしを積む。
        検証に失敗したら、ストレージにも DB にも書かない。

    def（同期）で書いている理由は、録音のアップロード（AUD）と同じ。
    """
    if conversation.recording_count == 0:
        # 旧方式の会話（単一の録音）には POST /audio を使う（REC-35）
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "この会話は単一の録音を使います（POST /conversations/{id}/audio を使ってください）"
            ),
        )
    if position > conversation.recording_count:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"position は 1〜{conversation.recording_count} の範囲で指定してください",
        )

    data = _read_audio_within_limit(file)
    content_type = detect_audio_type(data)
    if content_type is None:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="m4a・mp3・WAV の音声だけを受け付けます",
        )

    key = conversation_recording_key(conversation.id, position)

    # 位置を先に押さえてから保存する（セルフレビューで気づいた。REC-34）。
    #
    # 逆の順番にすると、埋まっている位置へ別のキーで送られたときに、
    # 409 を返しながら先に入っていた録音の音声を上書きしてしまう
    # （保存先のキーは位置ごとに決まるため、同じ場所に別の音声が書かれる）。
    try:
        recording = crud_recording.reserve_recording(
            db,
            conversation,
            position=position,
            audio_key=key,
            content_type=content_type,
        )
    except PositionTakenError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{position} 本目の録音はすでにあります",
        ) from error

    try:
        storage.put_object(key, data, content_type=content_type, settings=storage_settings)
    except storage.CONNECTION_ERRORS:
        # 押さえた行を取り消す。残すと「行はあるが音声が無い」録音になり、
        # その位置が埋まったままで送り直せなくなる
        crud_recording.discard_recording(db, recording)
        raise _storage_unavailable() from None

    _enqueue_transcription_if_complete(db, conversation, user=user, queue=queue)
    idempotency.complete(
        kind="recording", resource_id=recording.id, response_status=status.HTTP_201_CREATED
    )
    return RecordingRead.model_validate(recording)


@router.get(
    "/conversations/{conversation_id}/recordings/{recording_id}",
    response_class=Response,
    responses={
        status.HTTP_200_OK: {
            "content": {"audio/mp4": {}, "audio/mpeg": {}, "audio/wav": {}},
            "description": "録音のバイト列",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": (
                "会話記録が存在しない、他のユーザーの会話記録、またはその会話の録音ではない"
            ),
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "録音の保存先に接続できない"},
    },
)
def get_recording_audio(
    conversation: OwnedConversation,
    recording_id: int,
    db: DbSession,
    storage_settings: StorageSettings,
) -> Response:
    """録音 1 本を返す（REC-37）。

    会話を先に確かめる理由:
        持ち主の確認は会話の側で行う（OwnedConversation）。
        そのうえで「その会話の録音か」を確かめるので、他人の録音 ID を
        渡されても 404 になる。

    ヘッダーは単一の録音（AUD-12）と同じ。第三者の声を含むため、
    共有キャッシュに置かせない。
    """
    no_audio = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="録音がありません")
    recording = crud_recording.get_recording(db, recording_id, conversation_id=conversation.id)
    if recording is None:
        raise no_audio
    try:
        stored = storage.get_object(recording.audio_key, settings=storage_settings)
    except storage.ObjectNotFoundError:
        raise no_audio from None
    except storage.CONNECTION_ERRORS:
        raise _storage_unavailable() from None

    return Response(
        content=stored.data,
        media_type=recording.content_type,
        headers={
            "Cache-Control": "private, no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post(
    "/conversations/{conversation_id}/draft-message",
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "会話記録が無い・他のユーザーのもの、または会話の要約がまだ無い",
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "文面を作れなかった（LLM に接続できない・モデルが無い）",
        },
    },
)
def create_draft_message(
    conversation: OwnedConversation,
    payload: DraftMessageCreate,
) -> DraftMessageRead:
    """会話をもとに、お礼メールの件名と本文の下書きを作って返す（#34）。

    保存しない理由（MSG-03）:
        下書きは利用者が直して使うもので、アプリが持ち続ける意味が薄い。
        保存しないので、作り直したいときはもう一度呼べばよい。

    ジョブにしない理由（MSG-04）:
        保存しないため、結果を受け取る先がこのリクエスト以外に無い。
        文字起こし・要約・推定はジョブにしているが、あれらは結果を DB に保存する。

    def（async def ではない）にしている理由:
        中で呼ぶ LLM への HTTP は同期の処理で、CPU では 1 分以上かかる。
        async def にすると、その間イベントループが止まって他のリクエストも待たされる。
        def にすると FastAPI がスレッドで実行するので、他のリクエストは進む
        （録音のアップロードと同じ理由）。

    要約が無いときに 404 を返す理由（MSG-07）:
        録音が無いときの GET /conversations/{id}/audio と揃える。
        文字起こしと要約が終われば作れるようになるので、
        利用者には「まだ無い」と伝わる形にする。
    """
    if not conversation.summary:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="会話の要約がありません",
        )

    # 宛先の名刺を決める（PART-39〜PART-42）。
    # サーバーが勝手に「先頭の参加者」を選ばない理由:
    #   誰宛てのお礼かは利用者にしか分からない。複数人いるのに自動で選ぶと、
    #   気づかないまま別の人宛ての文面が送られる
    card = _recipient_card(conversation, payload.recipient_card_id)
    try:
        draft = draft_message(
            name=card.name,
            company=card.company,
            met_at=conversation.met_at,
            summary=conversation.summary,
            purpose=payload.purpose,
        )
    except OllamaError:
        # 例外の中身（接続先など）はログにだけ残し、利用者には伝えない
        logger.exception("文面を作れませんでした: conversation=%s", conversation.id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="文面を作れませんでした（時間をおいて試してください）",
        ) from None

    logger.info(
        "文面を返します: conversation=%s / 目的=%s",
        conversation.id,
        payload.purpose.value,
    )
    return DraftMessageRead.model_validate(draft)
