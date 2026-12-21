"""再送の判定を route に差し込むための依存関係（#68）。

仕様は docs/specs/idempotency.md 第 4 章、理由は docs/28-idempotency.md。

依存関係にしている理由:
    登録の route は「名刺を作る」「音声を保存する」といった仕事に集中させたい。
    キーの確保・完了の記録・失敗したときの後始末を関数の中に書くと、
    同じ数行が 5 か所に並び、片方だけ直して食い違う。

yield する依存関係にしている理由:
    route が例外で終わったとき（保存先に繋がらない 503 など）に、
    確保したキーを手放す必要がある（IDEM-18）。FastAPI は yield した
    依存関係に route の例外を伝えるので、そこで後始末ができる。
"""

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Header, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import CurrentUser
from app.core.idempotency import normalize_key, request_fingerprint
from app.crud import card as crud_card
from app.crud import conversation as crud_conversation
from app.crud import idempotency as crud_idempotency
from app.crud import next_action as crud_next_action
from app.crud import note as crud_note
from app.crud import processing as crud_processing
from app.crud.idempotency import ClaimResult
from app.db.session import DbSession
from app.models.conversation import Conversation
from app.models.recording import Recording
from app.schemas.card import CardRead
from app.schemas.card_ocr import CardOcrDraft, CardOcrRead
from app.schemas.conversation import ConversationRead, RecordingRead
from app.schemas.next_action import NextActionRead
from app.schemas.note import NoteRead
from app.schemas.processing import ProcessingRead, StepRead

# 「処理中」に返す待ち時間（秒。IDEM-14）
RETRY_AFTER_SECONDS = 1

# 作られたものの種類ごとの読み直し方（IDEM-16）。
#
# 応答の本文を保存せず、ここから読み直す理由:
#   文字起こし・名刺画像・音声を二重に持たないため（IDEM-08）。
#   そのかわり、再送の応答は初回より新しい状態になることがある。
_LOADERS: dict[str, Callable[[Session, int, int], BaseModel | None]] = {
    "card": lambda db, resource_id, owner_id: (
        CardRead.model_validate(card)
        if (card := crud_card.get_card(db, resource_id, owner_id=owner_id)) is not None
        else None
    ),
    "conversation": lambda db, resource_id, owner_id: (
        ConversationRead.model_validate(conversation)
        if (conversation := crud_conversation.get_conversation(db, resource_id, owner_id=owner_id))
        is not None
        else None
    ),
    "recording": lambda db, resource_id, owner_id: (
        # 録音は会話の下にあるので、会話の持ち主を確かめてから読む（REC-37 と同じ）
        RecordingRead.model_validate(recording)
        if (recording := _owned_recording(db, resource_id, owner_id)) is not None
        else None
    ),
    # 再送に「作られたもの」ではなく“状態”を返すエンドポイント（#70 の再実行）。
    #
    # 種類を分ける理由（セルフレビューで気づいた）:
    #   再実行の応答は ProcessingRead / CardOcrRead で、会話や名刺そのものではない。
    #   kind を "conversation" / "card" にしていたため、同じキーの再送で
    #   まったく違う形の本文（ConversationRead / CardRead）が返っていた。
    "processing": lambda db, resource_id, owner_id: _processing_read(db, resource_id, owner_id),
    "card_ocr": lambda db, resource_id, owner_id: _card_ocr_read(db, resource_id, owner_id),
    "note": lambda db, resource_id, owner_id: (
        NoteRead.model_validate(note)
        if (note := crud_note.get_note(db, resource_id, owner_id=owner_id)) is not None
        else None
    ),
    # 次のアクション（#73。NACT-07）。会話をたどって持ち主を確かめる get_next_action で読む
    "next_action": lambda db, resource_id, owner_id: (
        NextActionRead.model_validate(action)
        if (action := crud_next_action.get_next_action(db, resource_id, owner_id=owner_id))
        is not None
        else None
    ),
}


def _processing_read(db: Session, conversation_id: int, owner_id: int) -> BaseModel | None:
    """工程の状態を読み直す（#70 の再実行の再送。PROC-31）。

    会話そのものではなく状態を返す理由:
        このエンドポイントの応答は ProcessingRead。再送でも同じ形を返さないと、
        クライアントが解釈できない（IDEM-16 は「ID から読み直す」であって
        「会話を返す」ではない）。
    """
    conversation = crud_conversation.get_conversation(db, conversation_id, owner_id=owner_id)
    if conversation is None:
        return None
    steps = crud_processing.build_processing_read(db, conversation)
    return ProcessingRead(
        conversation_id=conversation.id,
        steps={name: StepRead.model_validate(step) for name, step in steps.items()},
    )


def _card_ocr_read(db: Session, card_id: int, owner_id: int) -> BaseModel | None:
    """OCR の状態を読み直す（#70 の OCR の再試行の再送。PROC-42）。

    OCR を一度もしていない名刺は None を返す（GET /cards/{id}/ocr の 404 と同じ扱い）。
    """
    card = crud_card.get_card(db, card_id, owner_id=owner_id)
    if card is None or card.ocr_status is None:
        return None
    draft = CardOcrDraft.model_validate(card.ocr_draft) if card.ocr_draft is not None else None
    return CardOcrRead.model_validate({"status": card.ocr_status, "draft": draft})


def _owned_recording(db: Session, recording_id: int, owner_id: int) -> Recording | None:
    """ログイン中のユーザーの録音を 1 本返す（再送の読み直し用）。

    会話をたどって持ち主を確かめる理由:
        録音そのものは持ち主を持たない。会話が持つ owner_id（PART-06）で判断する。
    """
    return db.scalars(
        select(Recording)
        .join(Conversation, Conversation.id == Recording.conversation_id)
        .where(Recording.id == recording_id, Conversation.owner_id == owner_id)
    ).one_or_none()


class IdempotencyResponse(Exception):
    """組み立て済みの応答を、依存関係から返すための例外。

    例外にしている理由:
        依存関係は「route に渡す値」しか返せない。再送（完了済み）や 409 は
        route を動かさずに応答を返したいので、例外として投げ、
        app/main.py に登録したハンドラが中身の応答を返す。

    名前に Error を付けていない理由（noqa: N818）:
        これは失敗ではなく「もう答えが決まっている」ことを表す。
        200 や 201 を返す場合もあるため、Error と呼ぶと読み間違える。
    """

    def __init__(self, response: Response) -> None:
        self.response = response
        super().__init__("idempotency: 応答が決まっています")


def _conflict(code: str, detail: str, *, retry_after: int | None = None) -> JSONResponse:
    """409 の応答を組み立てる（IDEM-13）。

    本文を自分で組み立てる理由:
        HTTPException(detail=...) だと本文が {"detail": ...} の形に固定される。
        フロントは code を見て自動再送してよいかを決めるので、
        code と detail を同じ階層に置く（名刺の削除の 409 と同じ形）。
    """
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={"code": code, "detail": detail},
        headers=headers,
    )


@dataclass
class IdempotencyClaim:
    """確保したキー。route は成功したときに complete を呼ぶ。

    key が None の場合:
        クライアントが Idempotency-Key を送っていない（IDEM-02）。
        この仕組みは何もせず、route はこれまでどおり毎回新しく登録する。
    """

    db: Session
    owner_id: int
    key: str | None

    def complete(self, *, kind: str, resource_id: int, response_status: int) -> None:
        """登録できたことを記録する（IDEM-09）。

        route の最後（応答を返す直前）に呼ぶ。キーが無ければ何もしない。
        """
        if self.key is None:
            return
        crud_idempotency.complete(
            self.db,
            owner_id=self.owner_id,
            key=self.key,
            resource_kind=kind,
            resource_id=resource_id,
            response_status=response_status,
        )

    def release(self) -> None:
        """確保したキーを手放す（IDEM-18）。失敗したときに呼ぶ。"""
        if self.key is None:
            return
        crud_idempotency.release(self.db, owner_id=self.owner_id, key=self.key)


async def _prepare_claim(
    request: Request,
    user: CurrentUser,
    db: DbSession,
    idempotency_key: str | None,
    *,
    required: bool,
) -> IdempotencyClaim:
    """キーを確保し、再送なら初回の結果を返す（IDEM-10〜IDEM-18）。

    判定の順番:
        ① キーが無い            → 何もしない（これまでどおり）
        ② UUID の形でない       → 422
        ③ 初めて見るキー        → 確保して route を動かす
        ④ 完了済みで入力も同じ  → 初回の結果を読み直して返す
        ⑤ 完了済みだが入力が違う → 409 key_mismatch
        ⑥ 処理中                → 409 in_progress（Retry-After つき）

    route の例外で release する理由（IDEM-18）:
        保存先に繋がらない（503）など、何も作られずに終わった場合に
        キーの行を残すと、同じキーでの再試行が「完了済み（でも何も無い）」や
        「処理中」になり、二度と登録できなくなる。
    """
    if idempotency_key is None:
        if required:
            # 新しく作った API ではキーを必須にする（IDEM-03）。
            # 旧いアプリが使う経路が無いので、「防げないまま受け付ける」必要がない
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Idempotency-Key ヘッダー（UUID）を付けてください",
            )
        return IdempotencyClaim(db=db, owner_id=user.id, key=None)

    key = normalize_key(idempotency_key)
    if key is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Idempotency-Key は UUID の形で指定してください",
        )

    result, existing = crud_idempotency.claim(
        db,
        owner_id=user.id,
        key=key,
        method=request.method,
        path=request.url.path,
        request_hash=await request_fingerprint(request),
    )

    if result is ClaimResult.MISMATCH:
        raise IdempotencyResponse(
            _conflict(
                "key_mismatch",
                "同じ Idempotency-Key で、別の操作または別の入力が送られました",
            )
        )
    if result is ClaimResult.IN_PROGRESS:
        raise IdempotencyResponse(
            _conflict(
                "in_progress",
                "同じ Idempotency-Key の処理中です"
                "（しばらく待ってから同じ内容で送り直してください）",
                retry_after=RETRY_AFTER_SECONDS,
            )
        )
    if result is ClaimResult.COMPLETED:
        assert existing is not None  # COMPLETED のときは必ず行がある
        raise IdempotencyResponse(_replay(db, existing, owner_id=user.id))

    return IdempotencyClaim(db=db, owner_id=user.id, key=key)


def _replay(db: Session, existing: Any, *, owner_id: int) -> JSONResponse:
    """完了済みの操作に、初回と同じ成功コードで今の状態を返す（IDEM-16）。

    作られたものが無い場合は 404（IDEM-17）:
        そのあと削除されたか、持ち主が変わった。作り直すと
        「消したはずのものが戻る」ので、404 を返して終わりにする。
    """
    loader = _LOADERS.get(existing.resource_kind or "")
    if loader is None or existing.resource_id is None or existing.response_status is None:
        # 完了を記録する側（complete）が必ず 3 つとも入れるので、ここは通らない。
        # それでも 500 にせず、もう一度試せる 409 を返す
        raise IdempotencyResponse(
            _conflict("in_progress", "直前の登録の結果を確認できませんでした")
        )
    resource = loader(db, existing.resource_id, owner_id)
    if resource is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="この Idempotency-Key で作られたものは削除されています",
        )
    return JSONResponse(
        status_code=existing.response_status,
        content=jsonable_encoder(resource),
    )


async def get_idempotency_claim(
    request: Request,
    user: CurrentUser,
    db: DbSession,
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            description=(
                "端末が操作ごとに発行する UUID。通信が切れて送り直すときは同じ値を使う。"
                "省略すると毎回新しく登録される（二重登録は防げない）"
            ),
        ),
    ] = None,
) -> AsyncIterator[IdempotencyClaim]:
    """キーが任意のエンドポイント用（既にある 5 本。IDEM-02）。

    後始末（release）をここに書き、_prepare_claim に任せていない理由:
        async for で別の非同期ジェネレータに委譲すると、route の例外が
        委譲先の yield には伝わらない（委譲先は GeneratorExit で閉じられるだけ）。
        つまり、確保したキーを手放す except が動かない。
        テスト（test_a_503_releases_the_key）がこれを検出した。
    """
    claim = await _prepare_claim(request, user, db, idempotency_key, required=False)
    try:
        yield claim
    except Exception:
        claim.release()
        raise


async def get_required_idempotency_claim(
    request: Request,
    user: CurrentUser,
    db: DbSession,
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            description="端末が操作ごとに発行する UUID（必須）。送り直すときは同じ値を使う",
        ),
    ] = None,
) -> AsyncIterator[IdempotencyClaim]:
    """キーが必須のエンドポイント用（#69・#70 で作る API。IDEM-03）。

    任意版と分けている理由:
        必須かどうかは OpenAPI にも出したい情報で、route 側で
        「無ければ 422」と書くと、どのエンドポイントが必須なのかが
        ルータ関数を読まないと分からなくなる。

    後始末を書き写している理由は get_idempotency_claim と同じ。
    """
    claim = await _prepare_claim(request, user, db, idempotency_key, required=True)
    try:
        yield claim
    except Exception:
        claim.release()
        raise


Idempotency = Annotated[IdempotencyClaim, Depends(get_idempotency_claim)]
"""route の引数に書くための別名（OwnedCard などと同じ書き方）。キーは任意。"""

RequiredIdempotency = Annotated[IdempotencyClaim, Depends(get_required_idempotency_claim)]
"""キーを必須にするエンドポイント用の別名（IDEM-03）。"""
