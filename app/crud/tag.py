"""タグ（tags・card_tags）に対する DB 操作（docs/specs/tags.md）。

名刺を受け取る関数は、route の OwnedCard（ログイン中のユーザーの名刺）を渡される前提にする。
タグの持ち主には card.owner_id を使うので、「名刺とタグの持ち主が同じ」（TAG-06）が
引数の組み立て方だけで守られる。
"""

from collections.abc import Sequence

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.card import Card
from app.models.conversation import Conversation
from app.models.tag import TAG_SOURCE_AUTO, CardTag, ConversationTag, Tag


class TagNameConflictError(Exception):
    """自分の別のタグに同じ名前があるため、名前を変えられない（TAG-35）。

    HTTP の 409 にするのは route の仕事なので、crud は HTTPException を投げずに
    この例外で知らせる（get_card が 404 を投げない理由と同じ）。
    """


def get_tag(db: Session, tag_id: int, *, owner_id: int) -> Tag | None:
    """owner_id のユーザーのタグを 1 つ取得する。無い・他のユーザーのタグなら None。

    持ち主を SQL の条件に入れる理由は get_card と同じ（docs/09-authorization.md §3）。
    他のユーザーのタグは「存在しない」のと同じ結果になる（TAG-38, TAG-41）。
    """
    return db.scalars(select(Tag).where(Tag.id == tag_id, Tag.owner_id == owner_id)).one_or_none()


def rename_tag(db: Session, tag: Tag, name: str) -> Tag:
    """タグの名前を変える。自分の別のタグに同じ名前があれば TagNameConflictError（TAG-32〜37）。

    name は正規化した後の値を受け取る（app/schemas/tag.py の TagUpdate が正規化する）。

    「同じ名前があるか」を先に SELECT で確かめない理由（TAG-37）:
        確かめてから UPDATE するまでの間に、別のリクエストが同じ名前のタグを
        作るかもしれない（attach_tag の「探してから作る」と同じ問題）。
        一意制約（owner_id, name）に任せ、違反（IntegrityError）を 409 に変える。
        確かめる処理を足しても、この例外の扱いは結局要るので、1 つにまとめる。

    名前が今と同じなら何もしない理由（TAG-36）:
        自分自身と同じ名前は「すでにある名前」ではない。UPDATE しても一意制約には
        ぶつからないが、updated_at のような列を足したときに無駄な更新にならないよう、先に返す。

    付いていた名刺のタグの名前が変わる仕組み（TAG-34）:
        card_tags は tag_id でつないでいるので、tags の行の name を 1 か所変えれば、
        そのタグが付いたすべての名刺で新しい名前になる。名刺の側は書き換えない。
    """
    if tag.name == name:
        return tag
    tag.name = name
    try:
        db.commit()
    except IntegrityError:
        # commit に失敗したトランザクションはそのままでは使えないので、巻き戻す
        db.rollback()
        raise TagNameConflictError from None
    db.refresh(tag)
    return tag


def delete_tag(db: Session, tag: Tag) -> None:
    """タグを削除する。付いていた名刺からも外れ、名刺は残る（TAG-39〜TAG-41）。

    card_tags の行は、外部キーの ON DELETE CASCADE で DB が消す（TAG-40）。
    SQLAlchemy に中間テーブルの行を 1 行ずつ消させないので、何枚の名刺に
    付いていても DELETE は 1 本で済む。

    expire_all を呼ぶ理由:
        このセッションで読み込み済みの名刺の card.tags には、消したタグが残っている
        （DB の CASCADE は SQLAlchemy から見えず、セッションは expire_on_commit=False）。
        どの名刺に付いていたかを探すより、読み込み済みのものをすべて捨てる方が確実。
    """
    db.delete(tag)
    db.commit()
    db.expire_all()


def list_tags(db: Session, *, owner_id: int) -> Sequence[Tag]:
    """owner_id のユーザーのタグをすべて、名前の順に返す（TAG-10〜TAG-12）。

    collate("C") の理由は app/models/card.py の Card.tags を参照
    （DB の照合順序によらず、文字コード順に並べる）。
    """
    stmt = select(Tag).where(Tag.owner_id == owner_id).order_by(Tag.name.collate("C"))
    return db.scalars(stmt).all()


def _tag_id_for(db: Session, *, owner_id: int, name: str) -> int:
    """その名前のタグの ID を返す。無ければ作る（TAG-13、CTAG-09）。

    名刺に付けるとき（attach_tag）と会話に付けるとき（attach_conversation_tag）の
    両方から使う。2 か所に同じ SQL を書くと、片方だけ直して食い違う
    （#29 で Ollama の呼び出しを 1 か所にまとめたのと同じ理由）。
    """
    tag_id = db.scalar(
        insert(Tag)
        .values(owner_id=owner_id, name=name)
        .on_conflict_do_nothing(index_elements=[Tag.owner_id, Tag.name])
        .returning(Tag.id)
    )
    if tag_id is None:
        # もうあった。一意制約があるので、この条件で 1 行に決まる
        tag_id = db.scalars(select(Tag.id).where(Tag.owner_id == owner_id, Tag.name == name)).one()
    return tag_id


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
    tag_id = _tag_id_for(db, owner_id=card.owner_id, name=name)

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


def attach_tags_automatically(
    db: Session, conversation: Conversation, names: Sequence[str]
) -> tuple[int, int]:
    """今回の推定だけを会話と参加者の名刺に反映し、追加数をそれぞれ返す。

    名刺には別の商談のタグもあるので、名刺から会話へのコピーはしない。
    重複時は手動の付与を維持し、推定済み日時の保存と一緒に commit する。
    """
    cards = conversation.participants
    if not names or not cards:
        return 0, 0

    tag_ids = [
        _tag_id_for(db, owner_id=conversation.owner_id, name=name) for name in sorted(set(names))
    ]
    linked = db.scalars(
        insert(ConversationTag)
        .values([{"conversation_id": conversation.id, "tag_id": tag_id} for tag_id in tag_ids])
        .on_conflict_do_nothing(
            index_elements=[ConversationTag.conversation_id, ConversationTag.tag_id]
        )
        .returning(ConversationTag.tag_id)
    ).all()
    card_links = db.scalars(
        insert(CardTag)
        .values(
            [
                {"card_id": card.id, "tag_id": tag_id, "source": TAG_SOURCE_AUTO}
                for card in cards
                for tag_id in tag_ids
            ]
        )
        .on_conflict_do_nothing(index_elements=[CardTag.card_id, CardTag.tag_id])
        .returning(CardTag.tag_id)
    ).all()
    _forget_loaded_conversation_tags(db, conversation)
    for card in cards:
        _forget_loaded_tags(db, card)
    return len(linked), len(card_links)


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
    """読み込み済みのタグを捨て、次に触れたときに DB から読み直させる。

    なぜ必要か:
        attach_tag・detach_tag は card.tags を通さず、SQL（INSERT・DELETE）で
        card_tags を直接書き換える。セッションは expire_on_commit=False なので、
        commit しても読み込み済みの card.tags は古いまま残る。
        同じセッションで名刺を返すと、付けたはずのタグが出てこない。

    tag_links も捨てる理由（#29 のセルフレビューで気づいた）:
        API が返すタグ（CardRead.tags）は tag_links から読む（ATG-21）。
        tags だけを捨てても、読み込み済みの tag_links が古いままだと、
        同じセッションで名刺を返したときに、付けたはずのタグが出てこない。
        いまはタグを付け外しした直後に名刺を返す経路が無いので表には出ないが、
        「読み直させる」という約束が片方だけになっているのは危ない。
    """
    db.expire(card, ["tags", "tag_links"])


def attach_conversation_tag(db: Session, conversation: Conversation, name: str) -> tuple[Tag, bool]:
    """会話に name のタグを付ける。タグが無ければ作る（CTAG-08〜CTAG-11）。

    (タグ, 新しく付けたか) を返す。name は正規化した後の値を受け取る。

    名刺の attach_tag と分けている理由:
        付ける相手のテーブルが違う（card_tags / conversation_tags）。
        タグを用意するところ（_tag_id_for）は共通にしている。

    持ち主の決め方（CTAG-06）:
        #67 から会話記録が自分で owner_id を持つ（PART-06）ので、そのまま使う。
        それ以前は名刺をたどっていたが、参加者が 0 人になりうるため変えた。
    """
    tag_id = _tag_id_for(db, owner_id=conversation.owner_id, name=name)

    linked = db.scalar(
        insert(ConversationTag)
        .values(conversation_id=conversation.id, tag_id=tag_id)
        .on_conflict_do_nothing(
            index_elements=[ConversationTag.conversation_id, ConversationTag.tag_id]
        )
        .returning(ConversationTag.tag_id)
    )
    db.commit()
    _forget_loaded_conversation_tags(db, conversation)

    tag = db.get_one(Tag, tag_id)
    return tag, linked is not None


def detach_conversation_tag(db: Session, conversation: Conversation, tag_id: int) -> bool:
    """会話からタグを外す。外せたら True（CTAG-12・CTAG-13）。

    タグそのもの（tags の行）は残す。他の会話や名刺に付いていることがあるため。

    他のユーザーのタグを外せない理由:
        conversation_tags には、この会話（＝この持ち主）に付いたタグしか入っていない。
        他のユーザーのタグ ID を指定しても、この条件に合う行が無いので False になる。
    """
    result = db.execute(
        delete(ConversationTag).where(
            ConversationTag.conversation_id == conversation.id,
            ConversationTag.tag_id == tag_id,
        )
    )
    db.commit()
    _forget_loaded_conversation_tags(db, conversation)
    # rowcount の扱いは detach_tag と同じ（CursorResult だが mypy には Result に見える）
    deleted: int = result.rowcount  # type: ignore[attr-defined]
    return deleted > 0


def _forget_loaded_conversation_tags(db: Session, conversation: Conversation) -> None:
    """読み込み済みの conversation.tags を捨て、次に触れたときに読み直させる。

    理由は _forget_loaded_tags と同じ。付け外しは SQL で直接行うので、
    セッションが持っている古い一覧をそのまま返さないようにする。
    """
    db.expire(conversation, ["tags"])
