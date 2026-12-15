"""タグ（tags・card_tags）に対する DB 操作（docs/specs/tags.md）。

名刺を受け取る関数は、route の OwnedCard（ログイン中のユーザーの名刺）を渡される前提にする。
タグの持ち主には card.owner_id を使うので、「名刺とタグの持ち主が同じ」（TAG-06）が
引数の組み立て方だけで守られる。
"""

from collections.abc import Sequence

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.card import Card
from app.models.tag import CardTag, Tag


def list_tags(db: Session, *, owner_id: int) -> Sequence[Tag]:
    """owner_id のユーザーのタグをすべて、名前の順に返す（TAG-10〜TAG-12）。

    collate("C") の理由は app/models/card.py の Card.tags を参照
    （DB の照合順序によらず、文字コード順に並べる）。
    """
    stmt = select(Tag).where(Tag.owner_id == owner_id).order_by(Tag.name.collate("C"))
    return db.scalars(stmt).all()


def attach_tag(db: Session, card: Card, name: str) -> tuple[Tag, bool]:
    """名刺に name のタグを付ける。タグが無ければ作る。(タグ, 新しく付けたか) を返す。

    name は正規化した後の値を受け取る（app/schemas/tag.py の TagAttach が正規化する）。

    「探してから作る」ではなく INSERT ... ON CONFLICT DO NOTHING にする理由（TAG-15）:
        探して無ければ作る、の 2 段に分けると、同じ名前を素早く 2 回送ったときに
        両方のリクエストが「無い」と判断して両方が INSERT し、片方が一意制約の違反で
        500 になる。ON CONFLICT DO NOTHING は「入れてみて、一意制約にぶつかったら
        何もしない」を 1 つの文で行うので、間に割り込まれる隙が無い。
        ぶつかったときは RETURNING が何も返さないので、そのときだけ既存の行を読む。

        中間テーブルへの追加も同じ書き方にし、ぶつかったら「もう付いていた」と判断する。

    insert を sqlalchemy.dialects.postgresql から import している理由:
        ON CONFLICT は PostgreSQL の SQL（標準の SQL には無い）なので、
        SQLAlchemy でも PostgreSQL 用の insert にだけ on_conflict_do_nothing がある。
    """
    owner_id = card.owner_id
    tag_id = db.scalar(
        insert(Tag)
        .values(owner_id=owner_id, name=name)
        .on_conflict_do_nothing(index_elements=[Tag.owner_id, Tag.name])
        .returning(Tag.id)
    )
    if tag_id is None:
        # もうあった。一意制約があるので、この条件で 1 行に決まる
        tag_id = db.scalars(select(Tag.id).where(Tag.owner_id == owner_id, Tag.name == name)).one()

    linked = db.scalar(
        insert(CardTag)
        .values(card_id=card.id, tag_id=tag_id)
        .on_conflict_do_nothing(index_elements=[CardTag.card_id, CardTag.tag_id])
        .returning(CardTag.tag_id)
    )
    db.commit()
    _forget_loaded_tags(db, card)

    tag = db.get_one(Tag, tag_id)
    return tag, linked is not None


def detach_tag(db: Session, card: Card, tag_id: int) -> bool:
    """名刺からタグを外す。外せたら True、付いていなければ False（TAG-17〜TAG-21）。

    消すのは card_tags の行だけで、タグそのもの（tags の行）は残す（TAG-21）。
    どの名刺にも付いていないタグになっても、また付けるときに同じタグを使えるようにする。

    タグの持ち主を条件に足していない理由:
        card はログイン中のユーザーの名刺で、card_tags には同じ持ち主のタグしか
        入らない（attach_tag が card.owner_id のタグだけを付ける）。
        他のユーザーのタグの ID を送られても、この名刺の行は 0 件になり False を返す。
    """
    result = db.execute(delete(CardTag).where(CardTag.card_id == card.id, CardTag.tag_id == tag_id))
    db.commit()
    _forget_loaded_tags(db, card)
    # rowcount は DELETE で消えた行の数。0 なら付いていなかった。
    # delete() の結果は CursorResult なので rowcount を持つ（mypy には Result として見える。
    # app/crud/card.py の update_card_ocr と同じ）
    deleted: int = result.rowcount  # type: ignore[attr-defined]
    return deleted > 0


def _forget_loaded_tags(db: Session, card: Card) -> None:
    """読み込み済みの card.tags を捨て、次に触れたときに DB から読み直させる。

    なぜ必要か:
        attach_tag・detach_tag は card.tags を通さず、SQL（INSERT・DELETE）で
        card_tags を直接書き換える。セッションは expire_on_commit=False なので、
        commit しても読み込み済みの card.tags は古いまま残る。
        同じセッションで名刺を返すと、付けたはずのタグが出てこない。
    """
    db.expire(card, ["tags"])
