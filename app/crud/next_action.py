"""次のアクション（next_actions）に対する DB 操作（docs/specs/next-actions.md）。

アクションは持ち主の列を持たないため（NACT-01）、「自分のアクションか」は
conversations との JOIN で、会話の持ち主（conversations.owner_id）を見て決める
（メモ・録音と同じ考え方。docs/09-authorization.md §3）。
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, contains_eager, raiseload

from app.models.card import Card
from app.models.conversation import Conversation
from app.models.next_action import NextAction
from app.schemas.next_action import NextActionCreate, NextActionStatus, NextActionUpdate


def create_next_action(
    db: Session, payload: NextActionCreate, *, conversation_id: int
) -> NextAction:
    """会話にアクションを 1 件登録して返す（NACT-06）。

    持ち主の確認をここで行わない理由:
        呼ぶ前に route の依存関係（OwnedConversation）が、会話がログイン中の
        ユーザーのものかを確かめている（メモ・会話記録と同じ分担）。
    """
    action = NextAction(**payload.model_dump(), conversation_id=conversation_id)
    db.add(action)
    db.commit()
    db.refresh(action)
    return action


def get_next_action(db: Session, next_action_id: int, *, owner_id: int) -> NextAction | None:
    """アクションを 1 件取得する。自分のものでなければ None を返す（NACT-03）。

    JOIN して SQL の条件に持ち主を入れる理由は crud/note.py の get_note と同じ
    （取得してから比べる書き方だと、比べ忘れたときに他人のものを返す）。
    """
    stmt = (
        select(NextAction)
        .join(Conversation, Conversation.id == NextAction.conversation_id)
        .where(NextAction.id == next_action_id, Conversation.owner_id == owner_id)
    )
    return db.scalars(stmt).first()


def _open_first_order() -> tuple[Any, ...]:
    """未完了 → 期限の早い順（期限なしは最後）→ id の順（NACT-08・NACT-10）。

    nulls_last() が要る理由:
        PostgreSQL は昇順のとき NULL を最後に置くのが既定だが、それに頼らず
        「期限なしは最後」を SQL に書いておく（名刺の一覧の CARD-17 と同じ）。
    """
    return (NextAction.due_date.asc().nulls_last(), NextAction.id.asc())


def list_conversation_next_actions(db: Session, conversation_id: int) -> Sequence[NextAction]:
    """会話のアクションを、未完了（期限順）→ 完了済み（新しい順）で返す（NACT-08）。

    1 本の ORDER BY で書いている理由:
        「完了済みか」（completed_at IS NOT NULL）を先頭のキーにすると、
        false（未完了）が先に並ぶ。その中の並べ方は未完了と完了済みで違うので、
        それぞれの行で、関係の無いキーが NULL になるようにして並べる。
            completed_at … 未完了の行ではもともと NULL
            due_date     … CASE で、完了済みの行では NULL にする
        完了済みの行で due_date を見ないのは、同じ時刻に完了したものを
        id の順に並べるため（期限で並べ替えない。レビューで気づいた）。
    """
    open_due_date = case((NextAction.completed_at.is_(None), NextAction.due_date))
    stmt = (
        select(NextAction)
        .where(NextAction.conversation_id == conversation_id)
        .order_by(
            NextAction.completed_at.is_not(None),
            NextAction.completed_at.desc().nulls_last(),
            open_due_date.asc().nulls_last(),
            NextAction.id.asc(),
        )
    )
    return db.scalars(stmt).all()


def list_next_actions(
    db: Session,
    *,
    owner_id: int,
    status: NextActionStatus,
    limit: int,
    offset: int,
) -> Sequence[NextAction]:
    """ログイン中のユーザーのアクションを、会話をまたいで返す（NACT-09〜NACT-11）。

    元の会話（id・会った日時・イベント名・参加者）も一緒に読む。

    問い合わせの数を一定にする作り（NACT-11）:
        - 会話は、持ち主で絞るための JOIN をそのまま使って読む（contains_eager）。
          joinedload にすると、同じ表をもう 1 回結合する SQL になる
        - 参加者は selectinload で、ページに載る会話の分をまとめて 1 回で読む
        - 会話の課題（lazy="selectin"）は使わないので raiseload で読まない
        load_only で会話の列を絞るのは、文字起こし（数万文字になりうる）を運ばないため。
    """
    conversation = contains_eager(NextAction.conversation)
    stmt = (
        select(NextAction)
        .join(Conversation, Conversation.id == NextAction.conversation_id)
        .where(Conversation.owner_id == owner_id)
        .options(
            conversation.load_only(Conversation.id, Conversation.met_at, Conversation.event_name),
            conversation.raiseload(Conversation.pain_points),
            conversation.selectinload(Conversation.participants).load_only(Card.id),
            raiseload("*"),
        )
    )
    if status is NextActionStatus.OPEN:
        stmt = stmt.where(NextAction.completed_at.is_(None)).order_by(*_open_first_order())
    else:
        stmt = stmt.where(NextAction.completed_at.is_not(None)).order_by(
            NextAction.completed_at.desc(), NextAction.id.desc()
        )
    return db.scalars(stmt.limit(limit).offset(offset)).all()


def update_next_action(db: Session, action: NextAction, payload: NextActionUpdate) -> NextAction:
    """送られた項目だけを変える（NACT-12・NACT-13）。

    completed_at を DB の now() ではなくアプリの時計で入れる理由:
        PostgreSQL の now() は「トランザクションの開始時刻」で、同じトランザクションで
        完了にした複数件が同じ時刻になる。完了の新しい順（NACT-10）に並べる値なので、
        呼ばれた瞬間の時刻を入れる。

    もう完了しているときに completed_at を変えない理由（NACT-13）:
        二度押しや再送で「完了にした日」が後ろにずれないようにする。

    COALESCE を UPDATE 文に書く理由（レビューで気づいた）:
        手元のオブジェクトで「未完了か」を見てから時刻を入れると、二度押しで
        2 つの PATCH がほぼ同時に届いたとき、どちらも「未完了」を読み、
        後から書く側が最初の時刻を上書きする。
        COALESCE(completed_at, :now) なら、DB が書き込む瞬間の値で決まる。
    """
    fields = payload.model_fields_set
    if "content" in fields and payload.content is not None:
        action.content = payload.content
    if "due_date" in fields:
        action.due_date = payload.due_date
    if "completed" in fields:
        if payload.completed:
            # 属性に SQL の式を入れると、UPDATE 文の中で評価される（commit 後の refresh で値になる）
            action.completed_at = func.coalesce(NextAction.completed_at, datetime.now(UTC))
        else:
            action.completed_at = None
    db.commit()
    db.refresh(action)
    return action


def delete_next_action(db: Session, action: NextAction) -> None:
    """アクションを削除する（物理削除。NACT-15）。"""
    db.delete(action)
    db.commit()
