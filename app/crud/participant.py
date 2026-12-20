"""会話の参加者（conversation_participants）の DB 操作。

仕様は docs/specs/conversation-participants.md、理由は docs/27-conversation-participants.md。

モデルの関係（Conversation.participants）を使わずに SQL を書く理由:
    1 回の PUT で「追加」と「削除」をまとめて反映する必要がある（PART-22）。
    ORM のリストを差し替える書き方だと、発行される SQL の順番が
    SQLAlchemy の判断になり、どこまで反映されたかを読みづらい。
    書き込みの経路をこのファイルの SQL に 1 本化し、
    モデルの関係は読むためだけに使う（PART-16）。
"""

from collections.abc import Iterable, Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError, InvalidRequestError
from sqlalchemy.orm import Session, selectinload

from app.models.card import Card
from app.models.conversation import Conversation
from app.models.conversation_participant import ConversationParticipant


class ParticipantsMismatchError(Exception):
    """会話の現在の参加者が、クライアントが把握していた集合と違うことを表す。

    crud は HTTP を知らない層なので、409 を直接返さずにこの例外を送出する。
    409 に変換するのは routes の役目（PersonMismatchError と同じ）。
    """


class CardVanishedError(Exception):
    """参加者に加えようとした名刺が、route が存在を確かめたあとに消えたことを表す。

    route が 404 に変換する（PART-24 と同じ文面）。
    「タブレットで参加者を直している間に、スマホで名刺を消す」は普通に起きる順番なので、
    外部キー違反をそのまま 500 にせず、「名刺が見つかりません」を返す
    （人物の PersonVanishedError と同じ考え方）。
    """


class ConversationVanishedError(Exception):
    """参加者を変えようとした会話が、その間に別の端末で削除されたことを表す。

    route が 404 に変換する。「スマホで消して、タブレットで参加者を直す」は
    普通に起きる順番なので、500 ではなく「会話記録が見つかりません」を返す。
    """


def participant_card_ids(db: Session, conversation_id: int) -> list[int]:
    """その会話に参加している名刺の ID を、昇順で返す（PART-21）。

    並び順を SQL で決める理由:
        指定しないと DB の都合で変わる。クライアントは集合として比較するが、
        表示や比較のしやすさのために毎回同じ並びで返す。
    """
    rows = db.scalars(
        select(ConversationParticipant.card_id)
        .where(ConversationParticipant.conversation_id == conversation_id)
        .order_by(ConversationParticipant.card_id)
    ).all()
    return list(rows)


def add_participant(db: Session, *, conversation_id: int, card_id: int) -> None:
    """参加者を 1 枚足す。もう参加していれば何もしない。

    commit しない理由:
        会話を作るときに呼ばれる（PART-38）。会話の INSERT と
        参加者の INSERT を 1 つのトランザクションで確定させたいので、
        確定は呼び出し側に任せる。

    ON CONFLICT DO NOTHING にする理由:
        「探してから入れる」の 2 段に分けると、同じ操作を素早く 2 回送ったときに
        両方が「無い」と判断して両方が INSERT し、片方が主キーの違反で 500 になる
        （タグと同じ。docs/specs/tags.md TAG-15）。
    """
    db.execute(
        insert(ConversationParticipant)
        .values(conversation_id=conversation_id, card_id=card_id)
        .on_conflict_do_nothing(
            index_elements=[
                ConversationParticipant.conversation_id,
                ConversationParticipant.card_id,
            ]
        )
    )


def owned_card_ids(db: Session, card_ids: Iterable[int], *, owner_id: int) -> set[int]:
    """指定した名刺のうち、そのユーザーのものとして実在する ID を返す（PART-24）。

    1 回の SELECT でまとめて確かめる理由:
        参加者は一度に何枚も指定される。1 枚ずつ問い合わせると枚数ぶん往復し、
        しかも「途中まで確かめた」状態で失敗しうる。
        呼び出し側は、返ってきた集合が指定と一致するかだけを見ればよい。
    """
    wanted = set(card_ids)
    if not wanted:
        return set()
    rows = db.scalars(select(Card.id).where(Card.id.in_(wanted), Card.owner_id == owner_id)).all()
    return set(rows)


def set_participants(
    db: Session, conversation: Conversation, *, expected_card_ids: set[int], card_ids: set[int]
) -> Conversation:
    """会話の参加者を、指定された集合そのものに入れ替える（PART-22〜PART-28）。

    呼ぶ前に、route が会話の持ち主（OwnedConversation）と、
    指定された名刺がすべてそのユーザーのものであること（owned_card_ids）を
    確かめている（PART-27）。

    会話の行をロックしてから照合する理由（PART-28）:
        照合してから書き換えるまでの間に、別の端末が同じ会話の参加者を
        変えるかもしれない。会話の行を読むと同時にロックすると、
        もう一方は「こちらが commit するまで待つ → 変わった値を読む →
        照合に失敗して 409」になり、先に入った変更が黙って消えない。

    FOR UPDATE ではなく FOR NO KEY UPDATE にする理由:
        参加者・メモ・タグ・課題を足すとき、PostgreSQL は外部キーの確認のため
        conversations の行に FOR KEY SHARE のロックをかける。
        FOR UPDATE はこれとぶつかるが、FOR NO KEY UPDATE はぶつからない。
        参加者の更新どうしはぶつかるので、照合には十分
        （people.md PSN-36 と同じ判断）。

    追加と削除を 1 つのトランザクションで行う理由（PART-22）:
        途中で確定すると、通信が切れたときに「削除だけ反映された」
        状態が残り、参加者が意図せず減る。
    """
    try:
        db.refresh(conversation, with_for_update={"key_share": True})
    except InvalidRequestError as error:
        db.rollback()
        raise ConversationVanishedError from error

    current = set(participant_card_ids(db, conversation.id))
    if current != expected_card_ids:
        # 何も変えないので、ロックを放すために巻き戻す
        db.rollback()
        raise ParticipantsMismatchError

    to_remove = current - card_ids
    to_add = card_ids - current

    if to_remove:
        db.execute(
            delete(ConversationParticipant).where(
                ConversationParticipant.conversation_id == conversation.id,
                ConversationParticipant.card_id.in_(to_remove),
            )
        )
    try:
        for card_id in sorted(to_add):
            add_participant(db, conversation_id=conversation.id, card_id=card_id)
        db.commit()
    except IntegrityError as error:
        # route が名刺の持ち主を確かめたあとに、別の端末がその名刺を消していた。
        # 外部キー違反をそのまま上げると 500 になるので、404 に翻訳させる（PART-24）。
        # 削除も含めて 1 つのトランザクションなので、巻き戻せば 1 件も変わらない
        db.rollback()
        raise CardVanishedError from error
    # 読み込み済みの participants は古いままなので捨てる（タグと同じ理由）。
    # last_met_at に相当する計算列は会話には無いので、refresh ではなく expire で足りる
    db.expire(conversation, ["participants"])
    return conversation


def conversations_losing_last_participant(db: Session, card_id: int) -> Sequence[int]:
    """この名刺を消すと参加者が 0 人になる会話の ID を、昇順で返す（PART-31）。

    数え方:
        その名刺が参加している会話のうち、参加者が 1 人だけのもの。
        2 人以上いれば、この名刺を外しても他の参加者から開ける（PART-12）。

    名刺を消す前に呼ぶ:
        消してから数えると、参加関係が ON DELETE CASCADE で先に消えてしまい、
        「0 人になる会話」を見つけられない。

    数える前に会話の行をロックする理由（セルフレビューで気づいた）:
        ロックが無いと、数えたあと削除するまでの間に、別の端末が
        PUT /conversations/{id}/participants で参加者を減らせる。
        「2 人いるから確認は要らない」と判断した直後に 1 人になると、
        確認を求めずに未割当の会話ができる（PART-31 の約束が守られない）。
        参加者の更新と同じ FOR NO KEY UPDATE で、どちらかを待たせる。

    ID の昇順に 1 行ずつロックする理由:
        複数の会話をロックする操作どうしが交差したとき、順番がばらばらだと
        お互いの相手を待ち合ってデッドロックになる
        （人物の _lock_people と同じ）。
    """
    # 先にこの名刺が参加している会話を押さえる（数える前にロックする）
    joined_conversation_ids = db.scalars(
        select(ConversationParticipant.conversation_id)
        .where(ConversationParticipant.card_id == card_id)
        .order_by(ConversationParticipant.conversation_id)
    ).all()
    for conversation_id in joined_conversation_ids:
        db.execute(
            select(Conversation.id)
            .where(Conversation.id == conversation_id)
            .with_for_update(key_share=True)
        )

    participant_count = (
        select(func.count())
        .select_from(ConversationParticipant)
        .where(ConversationParticipant.conversation_id == Conversation.id)
        # correlate(Conversation) を明示する理由:
        #   外側の問い合わせも conversation_participants を結合しているため、
        #   SQLAlchemy が「どちらを外側と見るか」を自動で決めると
        #   副問い合わせの FROM が空になり例外になる。
        #   外側と共有したいのは conversations だけなので、それだけを指定する
        .correlate(Conversation)
        .scalar_subquery()
    )
    rows = db.scalars(
        select(Conversation.id)
        .join(
            ConversationParticipant,
            ConversationParticipant.conversation_id == Conversation.id,
        )
        .where(ConversationParticipant.card_id == card_id, participant_count == 1)
        .order_by(Conversation.id)
    ).all()
    return list(rows)


def list_unassigned_conversations(
    db: Session, *, owner_id: int, limit: int = 50, offset: int = 0
) -> Sequence[Conversation]:
    """参加者が 1 人もいない会話を、新しい順に返す（PART-29・REC-28）。

    limit と offset を受け取る理由（REC-28）:
        未割当の会話は、名刺を消すたびに増えうる。全部返すと応答の大きさに
        上限が無くなるので、名刺の一覧（CARD-20〜）と同じ形で区切る。

    NOT EXISTS で書く理由:
        「参加者がいない」は、結合した結果が 0 行であることを確かめる条件。
        LEFT JOIN して NULL を探す書き方でもできるが、
        NOT EXISTS のほうが「1 行でも見つかったら打ち切る」ことを DB に伝えられる。
    """
    has_participant = (
        select(ConversationParticipant.card_id)
        .where(ConversationParticipant.conversation_id == Conversation.id)
        .exists()
    )
    stmt = (
        select(Conversation)
        # タグは会話ごとに返す（CTAG-15）。まとめて読まないと会話の件数だけ問い合わせが増える
        .options(
            selectinload(Conversation.tags),
            selectinload(Conversation.participants),
            # 録音も出力に入る（REC-38）。まとめて読まないと会話の件数だけ増える
            selectinload(Conversation.recordings),
        )
        .where(Conversation.owner_id == owner_id, ~has_participant)
        .order_by(Conversation.met_at.desc(), Conversation.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return db.scalars(stmt).all()
