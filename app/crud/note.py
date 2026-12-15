"""メモ（notes）に対する DB 操作。

会話記録（app/crud/conversation.py）と同じ作りにしてある。
メモは owner_id を持たないため、「自分のメモか」は cards との JOIN で判断する
（docs/specs/notes.md NOTE-03、docs/09-authorization.md §3）。
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.card import Card
from app.models.note import Note
from app.schemas.note import NoteCreate, NoteUpdate


def create_note(db: Session, payload: NoteCreate, *, card_id: int) -> Note:
    """メモを 1 件追加して、追加後のオブジェクトを返す。

    持ち主の確認をここで行わない理由:
        この関数を呼ぶ前に、route 側が「その名刺がログイン中のユーザーの
        ものか」を確かめている（会話記録と同じ分担）。
    """
    note = Note(**payload.model_dump(), card_id=card_id)
    db.add(note)
    db.commit()
    db.refresh(note)
    return note


def get_note(db: Session, note_id: int, *, owner_id: int) -> Note | None:
    """メモを 1 件取得する。自分のものでなければ None を返す。

    JOIN している理由:
        メモは持ち主を持たないため、cards をたどって
        「その名刺の持ち主がこのユーザーか」を確かめる必要がある。
        SQL の条件に入れることで、他人のメモはそもそも取得できない。

        db.get() は主キーだけで引くので、持ち主の条件を付けられない。
        「取得してから持ち主を比べる」書き方になり、比較を書き忘れると
        他人のメモを返してしまう（CARD-50 と同じ方針）。
    """
    stmt = (
        select(Note)
        .join(Card, Card.id == Note.card_id)
        .where(Note.id == note_id, Card.owner_id == owner_id)
    )
    return db.scalars(stmt).first()


def update_note(db: Session, note: Note, payload: NoteUpdate) -> Note:
    """メモを更新する。

    exclude_unset=True で「実際に送られた項目」だけを取り出す
    （詳細は docs/05-phase3-cards-crud.md 5.2）。
    """
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(note, field, value)
    db.commit()
    db.refresh(note)
    return note


def delete_note(db: Session, note: Note) -> None:
    """メモを削除する（物理削除）。名刺や他のメモには影響しない。"""
    db.delete(note)
    db.commit()
