"""名刺（cards）に対する DB 操作。

route からは関数として呼び、SQL は必ずこのファイルに置く。
ワーカー（OCR の完了処理など）は HTTP を通らないため route の関数を
呼べないが、ここの関数なら呼べる。

各関数が db を第一引数で受け取る理由:
    セッションを関数の内部で作らないことで、呼び出し側がトランザクションの
    範囲を決められる。複数の操作を 1 つのトランザクションにまとめたい場合に、
    関数を書き換えずに済む。
"""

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
