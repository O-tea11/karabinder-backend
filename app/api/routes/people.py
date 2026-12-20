"""人物（people）のエンドポイント。仕様は docs/specs/people.md 第 4 章。

人物とは:
    「同じ人の名刺」をまとめた束（PSN-01）。氏名は持たず、表示に使う値は
    属する名刺から読む。まとめ方・外し方は名刺の側のエンドポイント
    （PATCH /cards/{card_id}/person）で行う。

prefix を付けずにパスを直接書いている理由:
    このファイルが扱うのは /people/{person_id} の 1 本だけで、
    prefix を付けても各関数が書く分は変わらない。notes.py と同じ形。

ログイン必須:
    引数の `user: CurrentUser` がトークンを検証する（app/api/deps.py）。
"""

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, status

from app.api.deps import CurrentUser, OwnedCard, card_not_found, person_not_found
from app.crud import person as crud_person
from app.crud.person import CardVanishedError, PersonMismatchError, PersonVanishedError
from app.db.session import DbSession
from app.schemas.card import CardRead
from app.schemas.conversation import with_card_context
from app.schemas.person import CardPersonUpdate, PersonRead

router = APIRouter(tags=["people"])

_PERSON_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "指定した id の人物が存在しない、または他のユーザーの人物",
    },
}

# 所属の変更では、名刺と人物のどちらでも 404 になりうる（PSN-30 の ① と ②）。
# OpenAPI の 404 は 1 つしか書けないので、両方を 1 つの説明にまとめる
_CARD_OR_PERSON_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": ("指定した id の名刺か人物が存在しない、または他のユーザーの名刺・人物"),
    },
    status.HTTP_409_CONFLICT: {
        "description": (
            "expected_person_id が現在の所属と違う（他の端末が先に所属を変えた）。"
            "何も変更していないので、名刺を取得し直してからやり直す"
        ),
    },
}


@router.get("/people/{person_id}", responses=_PERSON_NOT_FOUND)
def get_person(
    person_id: Annotated[
        int,
        Path(
            ge=1,
            description="人物の ID（名刺の応答の person_id）",
            examples=[101],
        ),
    ],
    user: CurrentUser,
    db: DbSession,
) -> PersonRead:
    """人物 1 人の名刺を、会話記録・メモ・タグごと取得する。

    この画面が要る理由:
        1 人の相手に名刺が複数枚あると（転職・部署異動）、名刺ごとに
        会話記録が分かれてしまう。「この人と何を話したか」を
        1 回の取得で読めるようにする（Issue #66）。

    ge=1 を付けている理由（PSN-25）:
        型が int なので /people/abc は FastAPI が 422 で弾くが、
        /people/0 や /people/-1 は型としては通ってしまう。
        人物の ID は 1 以上なので、DB に問い合わせる前に 422 にする。

    404 を自分で投げている理由:
        crud 層は「見つからない」を None で返す。これを HTTP の言葉に
        翻訳するのは route の仕事（cards.py の get_card と同じ）。

    responses に 404 を書いている理由:
        FastAPI が OpenAPI に自動で載せるのは、型注釈から分かる範囲
        （200 と 422）だけ。raise HTTPException は型注釈に現れないため、
        書かないとフロントの型に 404 が出てこない（CARD-13）。
    """
    person = crud_person.get_person_detail(db, person_id, owner_id=user.id)
    if person is None:
        raise person_not_found(person_id)
    read = PersonRead.model_validate(person)
    # 人物の詳細に入る会話も、その名刺の文脈で読む（PART-36）。
    # 名刺ごとに持ち主の名刺 ID が違うので、1 枚ずつ差し替える
    return read.model_copy(
        update={
            "cards": [
                card.model_copy(
                    update={"conversations": with_card_context(card.conversations, card.id)}
                )
                for card in read.cards
            ]
        }
    )


@router.patch("/cards/{card_id}/person", responses=_CARD_OR_PERSON_NOT_FOUND)
def update_card_person(
    card: OwnedCard,
    payload: CardPersonUpdate,
    user: CurrentUser,
    db: DbSession,
) -> CardRead:
    """名刺 1 枚の所属（person_id）を変える。

    人物の側ではなく名刺の側のパスにしている理由（PSN-04）:
        1 回の操作で動くのは名刺 1 枚だけ。「人物に名刺を足す」形にすると、
        複数枚をまとめて動かす API に見えてしまう。

    判定の順番（PSN-30）:
        ① 名刺が無い・他人の名刺           → 404（OwnedCard が投げる）
        ② 追加先の人物が無い・他人の人物   → 404（この関数で確かめる）
        ③ 現在の所属が expected と違う     → 409（crud が投げる）

        ② を crud ではなく route で行う理由:
            「見つからない」を 404 に翻訳するのは route の仕事で、
            crud 層は HTTP を知らない（cards.py の get_card と同じ）。

    本文の検証より先に名刺を確かめる理由（PSN-40）:
        FastAPI は依存関係（OwnedCard）を本文の検証より先に解決する。
        そのため、他人の名刺の id に不正な本文を送っても 422 ではなく
        404 が返り、「本文さえ直せば通る名刺がある」ことが分からない
        （CARD-65 と同じ）。

    responses に 404 と 409 を書いている理由:
        どちらも raise HTTPException で返すため、型注釈からは分からず、
        書かないとフロントの型に出てこない（CARD-13）。
    """
    if payload.person_id is not None:
        target = crud_person.get_person(db, payload.person_id, owner_id=user.id)
        if target is None:
            raise person_not_found(payload.person_id)

    try:
        moved = crud_person.move_card_to_person(
            db,
            card,
            expected_person_id=payload.expected_person_id,
            person_id=payload.person_id,
        )
    except CardVanishedError as error:
        # 名刺を読んだあとに、別の端末がその名刺を消していた
        raise card_not_found(card.id) from error
    except PersonVanishedError as error:
        # 追加先の人物を確かめたあとに、別の端末がその人物を空にして消していた。
        # payload.person_id は None ではない（None では送出されない）
        assert payload.person_id is not None
        raise person_not_found(payload.person_id) from error
    except PersonMismatchError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="名刺の所属が変更されています",
        ) from error

    return CardRead.model_validate(moved)
