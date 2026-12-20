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

from fastapi import APIRouter, Path, status

from app.api.deps import CurrentUser, person_not_found
from app.crud import person as crud_person
from app.db.session import DbSession
from app.schemas.person import PersonRead

router = APIRouter(tags=["people"])

_PERSON_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "指定した id の人物が存在しない、または他のユーザーの人物",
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
    return PersonRead.model_validate(person)
