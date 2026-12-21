"""名刺（/cards）のエンドポイント。

このファイルが扱うのは HTTP のことだけ:
    URL とメソッドの対応、ステータスコードの選択、入出力のスキーマ。
    DB 操作は app/crud/card.py に委ねる。

すべてのエンドポイントがログイン必須（docs/specs/cards.md 第 10 章）:
    各関数の引数の `user: CurrentUser` がトークンを検証し、未ログインなら
    関数が呼ばれる前に 401 になる（app/api/deps.py）。
    crud には owner_id=user.id を渡し、ログイン中のユーザーの名刺だけを扱う。
"""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response, UploadFile, status
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy.orm.exc import StaleDataError

from app.api.deps import CurrentUser, JobQueue, OwnedCard, StorageSettings, card_not_found
from app.api.idempotency import Idempotency, RequiredIdempotency
from app.core import storage
from app.core.card_export import jst_day_range
from app.core.card_image import MAX_IMAGE_BYTES, card_image_key, detect_image_type
from app.crud import card as crud_card
from app.crud import participant as crud_participant
from app.db.session import DbSession
from app.models.card import OCR_STATUS_FAILED, Card
from app.models.tag import TAG_NAME_MAX_LENGTH
from app.schemas.card import CardCreate, CardDetailRead, CardRead, CardUpdate
from app.schemas.card_ocr import CardOcrDraft, CardOcrRead
from app.schemas.conversation import with_card_context
from app.schemas.tag import normalize_tag_name
from app.workers.queue import enqueue
from app.workers.tasks.ocr import run_card_ocr

# prefix を付けると、各関数では "" や "/{card_id}" だけを書けばよい。
# URL を変えるときに触るのがこの 1 行で済む。
# tags は /docs 上でエンドポイントをグループ化する見出しになる。
router = APIRouter(prefix="/cards", tags=["cards"])


# ストレージに接続できないときの 503（docs/specs/card-image.md §4.1、§5）。
# 捕まえる例外の組は app/core/storage.py の CONNECTION_ERRORS に置いてある
# （botocore を知るのはあのモジュールだけにする）。
# 文面は資源ごとに変えるので、組み立てはここ。
def _storage_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="画像の保存先に接続できません",
    )


@router.post("", status_code=status.HTTP_201_CREATED)
def create_card(
    payload: CardCreate, user: CurrentUser, db: DbSession, idempotency: Idempotency
) -> CardRead:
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
    # 同じ Idempotency-Key で送り直されたら、この名刺を返す（#68。IDEM-09）
    idempotency.complete(kind="card", resource_id=card.id, response_status=status.HTTP_201_CREATED)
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
    tag: Annotated[
        str | None,
        Query(
            max_length=TAG_NAME_MAX_LENGTH,
            description=(
                "タグの名前。このタグが付いた名刺だけを返す（完全一致。全角・半角は揃えて比べる）。"
                "空または未指定なら絞り込まない"
            ),
            examples=["展示会A"],
        ),
    ] = None,
    industry: Annotated[
        str | None,
        Query(
            max_length=100,
            description=(
                "業界。この業界の名刺だけを返す（完全一致。前後の空白は除く）。"
                "空または未指定なら絞り込まない"
            ),
            examples=["製造"],
        ),
    ] = None,
    # from は Python の予約語なので引数名にできない。alias でクエリパラメータの名前だけ from にする
    # （書き出しの GET /exports/cards.csv と同じ名前。docs/specs/card-filters.md FILT-05）
    met_from: Annotated[
        date | None,
        Query(
            alias="from",
            description="この日以降に会った名刺だけを返す（日本時間の日付。この日を含む）",
            examples=["2026-12-01"],
        ),
    ] = None,
    met_to: Annotated[
        date | None,
        Query(
            alias="to",
            description="この日までに会った名刺だけを返す（日本時間の日付。この日を含む）",
            examples=["2026-12-31"],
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
    # タグの名前は、付けるときと同じ正規化をしてから比べる（TAG-24）。
    # 正規化して空になる（空白だけ）なら絞り込まない（TAG-27。q と同じ扱い）
    tag_name = normalize_tag_name(tag) if tag is not None else ""

    # 業界・会った期間（docs/specs/card-filters.md）。
    #   業界は前後の空白を除き、空なら絞り込まない（FILT-04。q・tag と同じ扱い）。
    #   期間の区切り方と逆の期間の扱いは、書き出しと同じにする（FILT-05・FILT-08）。
    #   同じ期間を指定した一覧と CSV で、対象になる名刺がずれないように
    industry_name = industry.strip() if industry is not None else ""
    if met_from is not None and met_to is not None and met_from > met_to:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="from は to 以前の日付にしてください",
        )
    since, before = jst_day_range(met_from, met_to)

    cards = crud_card.list_cards(
        db,
        owner_id=user.id,
        q=q,
        tag=tag_name or None,
        industry=industry_name or None,
        met_from=since,
        met_before=before,
        limit=limit,
        offset=offset,
    )
    return [CardRead.model_validate(card) for card in cards]


@router.get(
    "/{card_id}",
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "指定した id の名刺が存在しない、または他のユーザーの名刺",
        },
    },
)
def get_card(card_id: int, user: CurrentUser, db: DbSession) -> CardDetailRead:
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

    会話記録を含めて返す理由:
        名刺を開いたときに「この人と何を話したか」を 1 回のリクエストで
        表示できるようにする（CARD-53）。
        一覧（GET /cards）には含めない。人数が増えるほど重くなるうえ、
        一覧で要るのは「誰がいるか」だけ。

        文字起こし（transcript）は含めない。この画面はいちばんよく開くので、
        全文を載せると開くたびに数 MB を転送することになる。
        全文は GET /conversations/{id} で取得する。

        メモ（notes）は本文をそのまま含める。人が手で書くもので 1 件が短く、
        名刺を開いたときにすぐ読みたいもの（NOTE-18）。
    """
    card = crud_card.get_card_detail(db, card_id, owner_id=user.id)
    if card is None:
        raise card_not_found(card_id)
    detail = CardDetailRead.model_validate(card)
    # 名刺の詳細に入る会話は、この名刺の文脈で読む（PART-36）
    return detail.model_copy(
        update={"conversations": with_card_context(detail.conversations, card.id)}
    )


@router.patch(
    "/{card_id}",
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "指定した id の名刺が存在しない、または他のユーザーの名刺",
        },
    },
)
def update_card(card: OwnedCard, payload: CardUpdate, db: DbSession) -> CardRead:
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
        確認は依存関係（app/api/deps.py の get_owned_card）が行う。
    """
    try:
        updated = crud_card.update_card(db, card, payload)
    except StaleDataError:
        # 取得してから UPDATE するまでの間に、他の人がこの名刺を削除した場合。
        # UPDATE 文が 0 行に一致し、SQLAlchemy が StaleDataError を投げる。
        # そのままだと 500（サーバーの不具合）になってしまうが、
        # 利用者にとっては「無い名刺を編集しようとした」なので 404 が正しい。
        db.rollback()
        raise card_not_found(card.id) from None

    return CardRead.model_validate(updated)


@router.delete(
    "/{card_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "指定した id の名刺が存在しない、または他のユーザーの名刺",
        },
        status.HTTP_409_CONFLICT: {
            "description": (
                "参加者がこの名刺だけの会話がある（PART-31）。名刺も会話も変更していない。"
                "本文の conversation_ids を利用者に見せ、"
                "残してよければ ?keep_unassigned=true を付けて送り直す"
            ),
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "名刺に画像があり、画像の保存先に接続できない（名刺は削除しない）",
        },
    },
)
def delete_card(
    card: OwnedCard,
    db: DbSession,
    storage_settings: StorageSettings,
    keep_unassigned: Annotated[
        bool,
        Query(
            description=(
                "参加者がこの名刺だけになる会話を、参加者なし（未割当）のまま残してよいか。"
                "false のまま、そういう会話があると 409 を返す"
            ),
        ),
    ] = False,
) -> Response:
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
        存在確認（依存関係の get_owned_card）で先に弾けるのが大半なので、
        ここに届くのは「確認した直後に消えた」ごく短い時間の競合だけ。

    関連データの扱い:
        名刺の画像・メモ・タグ・人物への所属は、名刺と一緒に消える。
        会話記録は #67 から**消さない**（PART-12）。消えるのは参加関係だけで、
        他の参加者が残っていれば、その名刺から同じ会話を開ける。

    参加者がこの名刺だけの会話があるときに 409 を返す理由（PART-31）:
        その会話は参加者が 0 人（未割当）になる。名刺を消すつもりだった人が
        「会話も消えた」と誤解しないよう、どの会話が未割当になるかを返して
        確認を求める。keep_unassigned=true を付けて送り直すと削除する。

        JSONResponse を直接返す理由:
            raise HTTPException(detail=...) だと本文が
            {"detail": {...}} と 1 段深くなる。フロントの提案は
            code・detail・conversation_ids が同じ階層にある形なので、
            応答を自分で組み立てる。

        戻り値の型を Response にしている理由:
            204 は本文を持てないため、FastAPI は「本文を返す型」を
            宣言した 204 のエンドポイントを起動時に拒む。
            応答そのものを返す型にすると、FastAPI は本文の形を決めず、
            こちらが組み立てた応答をそのまま返す。
    """
    # 画像を先に消してから行を消す（docs/specs/card-image.md IMG-06）。
    # 逆の順番で、行を消した後に画像の削除に失敗すると、誰からも見えない
    # 名刺画像（個人情報）が消す手段もなく残る。画像を先に消せば、失敗しても
    # 「画像なしの名刺」が残るだけで、もう一度削除すればよい（docs/11-card-image.md §7）
    if not keep_unassigned:
        # 画像を消す前に確かめる。先に画像を消すと、409 で「何も変更していない」と
        # 言いながら画像だけ消えてしまう
        unassigned = crud_participant.conversations_losing_last_participant(db, card.id)
        if unassigned:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "code": "last_participant",
                    "detail": "参加者のいない会話として残しますか",
                    "conversation_ids": list(unassigned),
                },
            )

    if card.image_key is not None:
        try:
            storage.delete_object(card.image_key, settings=storage_settings)
        except storage.CONNECTION_ERRORS:
            raise _storage_unavailable() from None

    crud_card.delete_card(db, card)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{card_id}/image",
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "指定した id の名刺が存在しない、または他のユーザーの名刺",
        },
        status.HTTP_413_CONTENT_TOO_LARGE: {"description": "画像が上限（10 MB）を超える"},
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE: {"description": "JPEG・PNG・HEIC 以外"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "画像の保存先に接続できない"},
    },
)
def upload_card_image(
    card: OwnedCard,
    file: UploadFile,
    db: DbSession,
    storage_settings: StorageSettings,
    queue: JobQueue,
    idempotency: Idempotency,
) -> CardRead:
    """名刺画像をアップロードする。撮り直しでは古い画像を置き換える。

    保存した後に OCR のジョブを積む（docs/specs/card-ocr.md §4.1）。OCR の結果は
    名刺には書き込まず、GET /cards/{card_id}/ocr で下書きとして返す。

    仕様は docs/specs/card-image.md §4、理由は docs/11-card-image.md。

    file: UploadFile について:
        引数を UploadFile 型にすると、FastAPI は multipart/form-data の
        「file」という項目をファイルとして受け取る（docs/11-card-image.md §2）。
        大きいファイルはメモリではなく一時ファイルに置かれる。

    処理の順番（IMG-10）:
        持ち主の確認 → 画像の検証 → ストレージに保存 → DB に記録。
        検証に失敗したら、ストレージにも DB にも何も書かない。
        保存してから DB に記録するのは、DB だけ先に書くと「画像が無いのに
        image_url を返す名刺」ができてしまうため。

    def（同期）で書いている理由:
        ファイルの読み出しも boto3 も同期の処理なので、async def にすると
        その間イベントループが止まる。def にすると FastAPI がスレッドで実行する
        （docs/01-fastapi.md の async の使い分け）。
    """
    # 上限 + 1 バイトまでしか読まない（IMG-08）。読めた長さが上限を超えていれば、
    # 全体を読まなくても「大きすぎる」と分かる。巨大なファイルをメモリに載せない
    data = file.file.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="画像が大きすぎます（上限 10 MB）",
        )
    if not data:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="画像が空です",
        )

    # 種類はリクエストの Content-Type ではなく、中身の先頭で判定する（IMG-09）
    content_type = detect_image_type(data)
    if content_type is None:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="JPEG・PNG・HEIC の画像だけを受け付けます",
        )

    key = card_image_key(card.id)
    try:
        storage.put_object(key, data, content_type=content_type, settings=storage_settings)
    except storage.CONNECTION_ERRORS:
        raise _storage_unavailable() from None

    updated = crud_card.set_card_image_key(db, card, key)
    _enqueue_card_ocr(db, updated, queue=queue)
    # 画像の保存とジョブの投入が済んでから記録する（#68）。
    # 503 で終わった場合は、依存関係がキーを手放すので同じキーで再試行できる（IDEM-18）
    idempotency.complete(kind="card", resource_id=updated.id, response_status=status.HTTP_200_OK)
    return CardRead.model_validate(updated)


@router.post(
    "/{card_id}/ocr/retry",
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "名刺が存在しない、または他のユーザーの名刺",
        },
        status.HTTP_409_CONFLICT: {
            "description": (
                "名刺に画像が無い、OCR がまだ動いている、または失敗していない（何も積まない）"
            ),
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "ジョブキューに接続できない",
        },
    },
)
def retry_card_ocr(
    card: OwnedCard,
    db: DbSession,
    queue: JobQueue,
    idempotency: RequiredIdempotency,
) -> CardOcrRead:
    """保存済みの画像で OCR をやり直す（#70。PROC-40〜PROC-43）。

    画像の再送が要らない理由（PROC-43）:
        画像はストレージに残っている（撮り直しでなければ同じもの）。
        もう一度送らせると、通信量も失敗する機会も増える。

    failed のときだけ受け付ける理由（PROC-41）:
        queued・running は動いている最中で、積み直すと 2 つ走る。
        done はやり直す必要がない。画像が無ければ読むものが無い。

    202 を返す理由:
        ここで行うのは「積んだ」ところまで。結果は GET /cards/{card_id}/ocr で
        確かめてもらう（会話の工程の再実行と同じ扱い）。
    """
    if card.image_key is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="この名刺には画像がありません（先に画像をアップロードしてください）",
        )
    if card.ocr_status != OCR_STATUS_FAILED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"いまやり直せません（状態: {card.ocr_status or 'なし'}）",
        )

    if not _enqueue_card_ocr(db, card, queue=queue):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="やり直しの受け付けに失敗しました（時間をおいて試してください）",
        )
    # kind を "card_ocr" にする理由は会話の工程の再実行と同じ
    # （再送に返すのは OCR の状態であって、名刺そのものではない）
    idempotency.complete(
        kind="card_ocr", resource_id=card.id, response_status=status.HTTP_202_ACCEPTED
    )
    db.refresh(card)
    draft = CardOcrDraft.model_validate(card.ocr_draft) if card.ocr_draft is not None else None
    return CardOcrRead.model_validate({"status": card.ocr_status, "draft": draft})


def _enqueue_card_ocr(db: DbSession, card: Card, *, queue: JobQueue) -> bool:
    """名刺画像の OCR のジョブを積む（docs/specs/card-ocr.md OCR-05、06）。

    ジョブ ID を先に作り、名刺に記録してから積む理由は crud_card.start_card_ocr を参照。
    ジョブの持ち主（user_id）は名刺の持ち主にする。card は OwnedCard で
    ログイン中のユーザーの名刺だと確かめてあるので、ログイン中のユーザーと同じになる。

    ジョブキュー（Redis）に接続できない場合:
        画像の保存はもう成功しているので、アップロード自体は 200 で返す（OCR-06）。
        OCR だけを「失敗」にしておき、利用者は手で入力するか、撮り直して再度試せる。
        503 にすると「画像の保存に失敗した」と誤解され、撮り直しを繰り返させてしまう。

    戻り値（#70 で追加）:
        積めたかどうか。アップロードの側は見ない（上のとおり 200 で返す）が、
        OCR の再試行（POST /cards/{card_id}/ocr/retry）は、積めなければ 503 を返す。
        やり直しを押したのに何も起きないまま 202 が返ると、
        クライアントは終わらないポーリングを始めてしまう（PROC-33 と揃える）。
    """
    job_id = str(uuid.uuid4())
    crud_card.start_card_ocr(db, card, job_id)
    try:
        enqueue(run_card_ocr, card.id, job_id, user_id=card.owner_id, queue=queue, job_id=job_id)
    except RedisError:
        crud_card.update_card_ocr(db, card.id, job_id, status="failed")
        db.refresh(card)
        return False
    return True


@router.get(
    "/{card_id}/image",
    response_class=Response,
    responses={
        status.HTTP_200_OK: {
            "content": {"image/jpeg": {}, "image/png": {}, "image/heic": {}, "image/heif": {}},
            "description": "名刺画像のバイト列",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "名刺が存在しない、他のユーザーの名刺、または画像が無い",
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "画像の保存先に接続できない"},
    },
)
def get_card_image(card: OwnedCard, db: DbSession, storage_settings: StorageSettings) -> Response:
    """名刺画像を返す。API がストレージから読んで中継する。

    中継する理由（署名付き URL にしない理由）は docs/11-card-image.md §3。
    他の API と同じ Bearer トークンで、同じ持ち主の確認がそのまま使える。

    Response を直接返している理由:
        戻り値が JSON ではなく画像のバイト列なので、Pydantic のモデルを通さず、
        中身と Content-Type をそのまま返す。

    付けているヘッダー:
        Cache-Control: private, no-cache（IMG-11）
            private  … 利用者の端末にだけ保存してよい（プロキシなどの共有キャッシュは不可）
            no-cache … 使う前に毎回サーバーに確かめる。URL が撮り直しで変わらないので、
                       古い画像を表示し続けないようにする
        X-Content-Type-Options: nosniff（IMG-12）
            ブラウザに中身から種類を推測させない。保存した Content-Type どおりに扱わせる
    """
    no_image = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="名刺の画像がありません")
    if card.image_key is None:
        raise no_image
    try:
        stored = storage.get_object(card.image_key, settings=storage_settings)
    except storage.ObjectNotFoundError:
        # DB にはキーがあるのにストレージに無い（IMG-13）。利用者から見れば画像が無いのと同じ
        raise no_image from None
    except storage.CONNECTION_ERRORS:
        raise _storage_unavailable() from None

    return Response(
        content=stored.data,
        media_type=stored.content_type,
        headers={"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff"},
    )


@router.get(
    "/{card_id}/ocr",
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "名刺が存在しない、他のユーザーの名刺、または OCR を一度もしていない",
        },
    },
)
def get_card_ocr(card: OwnedCard) -> CardOcrRead:
    """名刺画像の OCR の状態と下書きを返す（docs/specs/card-ocr.md §6）。

    スマホは画像のアップロード後、status が done か failed になるまでこれを呼び（ポーリング）、
    done なら下書き（draft）を入力欄に入れて見せる。ユーザーが確認・修正した値は
    PATCH /cards/{card_id} で送って確定する（下書きは名刺に書き込まない。OCR-19）。

    GET /jobs/{job_id} ではなく名刺ごとの URL にしている理由:
        スマホはジョブ ID を覚えておかなくても、名刺の ID だけで状態を確かめられる。
        状態は DB（cards.ocr_status）に持っているので、Redis にも依存しない。
    """
    if card.ocr_status is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OCR の結果がありません")

    draft = CardOcrDraft.model_validate(card.ocr_draft) if card.ocr_draft is not None else None
    return CardOcrRead.model_validate({"status": card.ocr_status, "draft": draft})
