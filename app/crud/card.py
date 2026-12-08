"""名刺（cards）に対する DB 操作。

route からは関数として呼び、SQL は必ずこのファイルに置く。
ワーカー（OCR の完了処理など）は HTTP を通らないため route の関数を
呼べないが、ここの関数なら呼べる。

各関数が db を第一引数で受け取る理由:
    セッションを関数の内部で作らないことで、呼び出し側がトランザクションの
    範囲を決められる。複数の操作を 1 つのトランザクションにまとめたい場合に、
    関数を書き換えずに済む。
"""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.card import Card
from app.schemas.card import CardCreate


def create_card(db: Session, payload: CardCreate) -> Card:
    """名刺を 1 件登録して、登録後のオブジェクトを返す。

    payload.model_dump() について:
        Pydantic のオブジェクトを dict に変換する（v1 の .dict() に相当）。
        CardCreate の項目名は Card の列名と一致させてあるため、
        そのまま Card(**data) に渡せる。
        一致させておくと、項目が増えてもこの関数を書き換えなくてよい。

    処理の流れ:
        db.add     … このセッションで「追加する予定」として登録する（まだ SQL は飛ばない）
        db.commit  … INSERT を実行してトランザクションを確定する
        db.refresh … DB が生成した値（id・created_at・updated_at）を読み直す

    db.refresh が必要な理由:
        created_at と updated_at は server_default=func.now() で
        「DB 側が値を入れる」列なので、INSERT する前の Python 側は値を知らない。
        refresh で DB から読み直すことで、レスポンスに正しい日時を載せられる。
        （id は INSERT 時の RETURNING で取得されるため refresh なしでも読める）

    commit をここで行う理由:
        「名刺を 1 件登録する」はそれ自体で完結した操作なので、
        この関数の中で確定させる。複数の操作をまとめたい場合は、
        commit しない関数を別に用意する方針にする。
    """
    card = Card(**payload.model_dump())
    db.add(card)
    db.commit()
    db.refresh(card)
    return card


def list_cards(db: Session, *, limit: int = 50, offset: int = 0) -> Sequence[Card]:
    """名刺を新しい順に取得する。

    SQLAlchemy 2.0 の書き方:
        select(Card) で SELECT 文を組み立て、db.scalars() で実行する。
        scalars() は「各行の 1 列目（= Card オブジェクト）」を取り出す。
        db.execute() だと行がタプルで返るため、Card だけが欲しい場合は
        scalars() の方が素直に書ける。

    order_by に id を足している理由:
        created_at は DB の now() で入るが、PostgreSQL の now() は
        「トランザクションの開始時刻」を返すため、同じトランザクションで
        登録した複数件はまったく同じ値になる。
        created_at だけで並べると、その中の順番は DB の都合で決まり、
        実行ごとに変わりうる。

        並び順が安定しないと、ページ分けで事故が起きる:
            1 ページ目に出た名刺が 2 ページ目にも出る（重複）
            どのページにも出てこない名刺ができる（取りこぼし）

        そこで「必ず一意に決まる値」である id を 2 番目の基準に足して、
        並び順を一意に確定させている（tie-breaker と呼ばれる）。

    LIMIT / OFFSET でページ分けする理由と限界:
        OFFSET は「先頭から n 件読み飛ばす」指定なので、ページが深くなると
        読み飛ばす分だけ遅くなる。件数が増えたら「前回の最後の id より小さい
        ものを取る」方式（カーソル方式）に変える余地がある。
        今回は社内向けで件数が限られるため、実装が単純な方を選んだ。

    引数の * について:
        * より後ろはキーワード専用引数になる。
        list_cards(db, 50, 0) と書けなくなるので、
        呼び出し側で limit と offset の順番を取り違えられない。
    """
    stmt = select(Card).order_by(Card.created_at.desc(), Card.id.desc()).limit(limit).offset(offset)
    return db.scalars(stmt).all()


def get_card(db: Session, card_id: int) -> Card | None:
    """名刺を 1 件取得する。見つからない場合は None を返す。

    db.get() を使う理由:
        主キーでの 1 件取得に特化したメソッドで、同じセッション内で
        すでに読み込んでいるオブジェクトがあれば SQL を発行せずに返す
        （識別マップによるキャッシュ）。

    404 をここで投げない理由:
        「見つからない」をどう扱うかは呼び出し側の判断。
        HTTP なら 404 だが、ワーカーから呼ぶ場合は「スキップして次へ」が
        正しいこともある。crud 層は HTTP を知らないままにしておく。
    """
    return db.get(Card, card_id)
