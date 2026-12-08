"""名刺（/cards）のエンドポイント。

このファイルが扱うのは HTTP のことだけ:
    URL とメソッドの対応、ステータスコードの選択、入出力のスキーマ。
    DB 操作は app/crud/card.py に委ねる。

すべてのエンドポイントがログイン必須（docs/specs/cards.md 第 10 章）:
    各関数の引数の `user: CurrentUser` がトークンを検証し、未ログインなら
    関数が呼ばれる前に 401 になる（app/api/deps.py）。
    crud には owner_id=user.id を渡し、ログイン中のユーザーの名刺だけを扱う。
"""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy.orm.exc import StaleDataError

from app.api.deps import CurrentUser
from app.crud import card as crud_card
from app.db.session import DbSession
from app.schemas.card import CardCreate, CardRead, CardUpdate

# prefix を付けると、各関数では "" や "/{card_id}" だけを書けばよい。
# URL を変えるときに触るのがこの 1 行で済む。
# tags は /docs 上でエンドポイントをグループ化する見出しになる。
router = APIRouter(prefix="/cards", tags=["cards"])


def _card_not_found(card_id: int) -> HTTPException:
    """「名刺が見つからない」の 404 を組み立てる。

    関数にまとめている理由:
        取得・編集・削除の 3 か所で同じ 404 を返すため。
        メッセージの文面がばらつくと、フロント側で
        「どのエンドポイントから来た 404 か」で表示を分けたくなってしまう。

    raise ではなく return にしている理由:
        呼び出し側に `raise _card_not_found(id)` と書かせることで、
        「ここで処理が終わる」ことがその行から読み取れる。
        関数の中で raise すると、呼び出し側は関数名を見るまで
        例外が飛ぶのか分からない。
    """
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        # 他人の名刺でも同じ文面にする（存在自体を知らせない。CARD-47）
        detail=f"名刺が見つかりません (id={card_id})",
    )


@router.post("", status_code=status.HTTP_201_CREATED)
def create_card(payload: CardCreate, user: CurrentUser, db: DbSession) -> CardRead:
    """名刺を登録する。

    引数の型で、値の取得元が決まる:
        payload: CardCreate  → Pydantic のモデルなのでリクエストボディ（JSON）
        db: DbSession        → Depends(get_db) の別名なので DB セッション

    ステータスコードを 201 にする理由:
        200（OK）ではなく 201（Created）は「新しいリソースを作った」という意味。
        クライアントは「作成されたのか、既にあったものが返ったのか」を
        ステータスコードだけで判断できる。

    検証はいつ行われるか:
        この関数が呼ばれる前。氏名が空・255 文字超・項目の型が違うといった
        入力は、FastAPI が 422 とエラー内容の JSON を返して終了する。
        つまりこの関数の中では「検証済みの値が来る」前提で書ける。

    model_validate を明示している理由:
        CardRead は from_attributes=True を持つので、Card をそのまま
        return しても FastAPI が変換してくれる。ここで明示しているのは、
        「DB のモデルから API のスキーマへ変換している」ことを
        コード上で見えるようにするため。
    """
    card = crud_card.create_card(db, payload, owner_id=user.id)
    return CardRead.model_validate(card)


@router.get("")
def list_cards(
    user: CurrentUser,
    db: DbSession,
    q: Annotated[
        str | None,
        Query(
            max_length=100,
            description=(
                "検索語。氏名・よみ・会社名のいずれかに部分一致する名刺だけを返す。"
                "英字の大文字小文字は区別しない。空または未指定なら全件"
            ),
            examples=["山田"],
        ),
    ] = None,
    limit: Annotated[
        int,
        Query(
            ge=1,
            le=100,
            description="取得する件数の上限（1〜100）",
        ),
    ] = 50,
    offset: Annotated[
        int,
        Query(
            ge=0,
            description="読み飛ばす件数。2 ページ目は offset=50 で取得する",
        ),
    ] = 0,
) -> list[CardRead]:
    """名刺を新しい順（登録日時の降順）に取得する。

    Query を使う理由:
        引数の型が Pydantic のモデルでも、パスに書いた名前でもない場合、
        FastAPI は自動的にクエリパラメータ（?limit=10&offset=0）として扱う。
        Query() を明示するのは、検証の条件と説明文を付けるため。

    ge / le について:
        ge = greater than or equal（以上）、le = less than or equal（以下）。
        ここで上限を 100 に制限しているのは、?limit=1000000 のような
        リクエストで DB とメモリに負荷がかかるのを防ぐため。
        条件を外れた値は、この関数に入る前に 422 で弾かれる。

    既定値を 50 にしている理由:
        クライアントが limit を付けずに呼んだ場合に、全件を返すのは危険
        （名刺が増えるほど遅くなる）。既定で区切っておく。

    戻り値を list[CardRead] にすると:
        FastAPI が「配列を返す」ことを OpenAPI に記載し、
        フロントの型生成でも CardRead[] になる。

    検索を別のパス（/cards/search など）にしなかった理由:
        返すもの（名刺の配列）も、並び順も、ページ分けの仕組みも
        一覧とまったく同じで、違うのは「絞り込むかどうか」だけ。
        パスを分けると、ページ分けや並び順を直すときに
        2 か所を同じように直さなければならなくなる。

        フロントから見ても、検索欄に文字を入れたら ?q= を足すだけで、
        呼び先を切り替える必要がない。

    max_length=100 を付けている理由:
        極端に長い検索語は、絞り込みの役に立たないうえ、
        全行に対する部分一致の比較を無駄に重くする。
        入口で断る。

    q が空文字のときに全件を返す理由:
        検索欄を空にした状態は「全件を見たい」であって、
        「空文字を含む名刺を探している」ではない。
        空白だけの入力も同じ扱いにする（仕様書 CARD-24）。
    """
    cards = crud_card.list_cards(db, owner_id=user.id, q=q, limit=limit, offset=offset)
    return [CardRead.model_validate(card) for card in cards]


@router.get(
    "/{card_id}",
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "指定した id の名刺が存在しない、または他のユーザーの名刺",
        },
    },
)
def get_card(card_id: int, user: CurrentUser, db: DbSession) -> CardRead:
    """名刺を 1 件取得する。

    card_id の取得元:
        デコレータのパスに書いた "{card_id}" と引数名が一致しているため、
        FastAPI は URL の一部（パスパラメータ）として扱う。
        型が int なので、/cards/abc のような URL は 422 で弾かれる。

    404 を自分で投げている理由:
        crud 層は「見つからない」を None で返す。これを HTTP の言葉
        （404 Not Found）に翻訳するのは route 層の仕事。
        raise すると、この行より後ろは実行されない。

    responses に 404 を書いている理由:
        FastAPI が OpenAPI に自動で載せるのは、関数の型注釈から分かる
        範囲（200 と 422）だけ。raise HTTPException は型注釈に現れないため、
        書かないと /docs に 404 が出てこない。
        フロントは OpenAPI から型を生成するので、
        「404 がありうる」ことを仕様として明示しておく必要がある。
    """
    card = crud_card.get_card(db, card_id, owner_id=user.id)
    if card is None:
        raise _card_not_found(card_id)
    return CardRead.model_validate(card)


@router.patch(
    "/{card_id}",
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "指定した id の名刺が存在しない、または他のユーザーの名刺",
        },
    },
)
def update_card(card_id: int, payload: CardUpdate, user: CurrentUser, db: DbSession) -> CardRead:
    """名刺の一部を更新する。

    更新できる項目:
        CardUpdate の全 10 項目。どれでも、いくつでも、好きな組み合わせで
        送れる（氏名だけ・連絡先 2 項目だけ・全項目まとめて、など）。

    PUT ではなく PATCH を使う理由:
        PUT は「送った内容で資源を置き換える」という意味なので、
        送らなかった項目は空になるのが本来の挙動。
        名刺の編集で欲しいのは「変えたい項目だけ送れば、残りは
        そのまま」なので、PATCH が適切。

        たとえば会社名と部署の 2 項目を直す場合:
            PATCH … その 2 項目だけ送る。残りの 8 項目は変わらない
            PUT   … 全 10 項目を送り直す。送り忘れた項目は空になる

        OCR の結果を人が直す画面では、変更した欄だけを送れば済むので、
        通信量も、2 人が同時に編集したときの上書きも減る。

    404 を先に確認する理由:
        存在しない id への編集は「作成」ではなく「間違い」として扱う。
        PATCH で新規作成（upsert）もできる設計にすると、
        id の指定ミスで知らないうちに名刺が増えてしまう。
    """
    card = crud_card.get_card(db, card_id, owner_id=user.id)
    if card is None:
        raise _card_not_found(card_id)

    try:
        updated = crud_card.update_card(db, card, payload)
    except StaleDataError:
        # 取得してから UPDATE するまでの間に、他の人がこの名刺を削除した場合。
        # UPDATE 文が 0 行に一致し、SQLAlchemy が StaleDataError を投げる。
        # そのままだと 500（サーバーの不具合）になってしまうが、
        # 利用者にとっては「無い名刺を編集しようとした」なので 404 が正しい。
        db.rollback()
        raise _card_not_found(card_id) from None

    return CardRead.model_validate(updated)


@router.delete(
    "/{card_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "指定した id の名刺が存在しない、または他のユーザーの名刺",
        },
    },
)
def delete_card(card_id: int, user: CurrentUser, db: DbSession) -> None:
    """名刺を削除する。

    204 No Content を返す理由:
        削除したあとに返すものが無い。200 で {"deleted": true} のような
        本文を返す作りもあるが、その値を見て処理を分ける必要がないので、
        「成功した。本文は無い」を 1 つで表す 204 を使う。
        戻り値の型を None にすると、FastAPI が本文なしで返す。

    存在しない id で 404 を返す理由:
        「消えている」結果は同じなので 204 を返す考え方（冪等性を
        重視する立場）もある。ここでは 404 にした。
        社内ツールで id を手で指定する場面があり、
        打ち間違いに気づけた方が安全だと判断した。

    取得してから DELETE するまでの間に行が消えていた場合:
        DELETE 文が 0 行に一致するが、SQLAlchemy はここでは例外を
        投げず、警告（SAWarning）を出すだけで処理を続ける。
        そのため、このエンドポイントは 204 を返す。

        編集（PATCH）と対応が違うのは、SQLAlchemy の挙動が違うため。
        0 行に一致したとき、UPDATE は StaleDataError を投げるが、
        DELETE は警告で済ませる。

        204 のままにしているのは、利用者の目的（この名刺を消す）が
        結果として達成されているため。誰が消したにせよ、
        もうその名刺は存在しない。
        存在確認（下の get_card）で先に弾けるのが大半なので、
        ここに届くのは「確認した直後に消えた」ごく短い時間の競合だけ。

    関連データの扱い:
        今は cards を参照するテーブルが無いので、行を消すだけで済む。
        会話記録（Issue #11）を追加したあとは、外部キーに
        ON DELETE CASCADE を付けるか、先に会話記録を消すかを
        そのときの Issue で決める。
    """
    card = crud_card.get_card(db, card_id, owner_id=user.id)
    if card is None:
        raise _card_not_found(card_id)

    crud_card.delete_card(db, card)
