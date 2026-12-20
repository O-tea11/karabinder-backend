"""会話の録音（recordings）の DB 操作。

仕様は docs/specs/conversation-notes-recordings.md 第 4 章。
"""

from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.conversation import Conversation
from app.models.recording import Recording


class PositionTakenError(Exception):
    """その位置にはもう録音が入っていることを表す（REC-34）。

    crud は HTTP を知らない層なので、409 を直接返さずにこの例外を送出する。
    409 に変換するのは routes の役目（ParticipantsMismatchError と同じ）。
    """


def list_recordings(db: Session, conversation_id: int) -> Sequence[Recording]:
    """その会話の録音を、位置の昇順で返す（REC-38）。

    並び順を SQL で決める理由:
        到着の順番は当てにならない（2 本目が先に届くことがある）。
        再生も文字起こしも録音した順で扱うので、位置で並べる。
    """
    stmt = (
        select(Recording)
        .where(Recording.conversation_id == conversation_id)
        .order_by(Recording.position)
    )
    return db.scalars(stmt).all()


def get_recording(db: Session, recording_id: int, *, conversation_id: int) -> Recording | None:
    """会話に属する録音を 1 本取得する。別の会話の録音なら None（REC-37）。

    conversation_id を条件に入れる理由:
        持ち主の確認は会話の側で済ませる（OwnedConversation）。
        録音 ID だけで引くと、他人の会話の録音 ID を渡されたときに
        「取ってから比べる」ことになり、比較を書き忘れると漏れる
        （docs/09-authorization.md §3 と同じ方針）。
    """
    stmt = select(Recording).where(
        Recording.id == recording_id, Recording.conversation_id == conversation_id
    )
    return db.scalars(stmt).one_or_none()


def create_recording(
    db: Session,
    conversation: Conversation,
    *,
    position: int,
    audio_key: str,
    content_type: str,
) -> Recording:
    """録音 1 本を記録する（REC-30）。

    呼ぶ前にストレージへ保存しておく:
        DB に先に書くと、保存に失敗したときに「あることになっているのに
        取れない録音」が残る（AUD-10 と同じ順番）。

    すでに埋まっている位置なら PositionTakenError を送出する理由（REC-34）:
        別の冪等キーで同じ位置に送られた場合は、上書きすると
        先に入った録音が消える。409 を返して利用者に選ばせる。
        同じキーの再送は、ここに来る前に #68 の仕組みが初回の結果を返す。

    一意制約に任せず先に確かめる理由:
        ここで弾ければ、ストレージへの保存をやり直させるだけで済む。
        一意制約の違反は 500 になりうるので、両方で守る。
    """
    taken = db.scalar(
        select(Recording.id).where(
            Recording.conversation_id == conversation.id, Recording.position == position
        )
    )
    if taken is not None:
        raise PositionTakenError
    recording = Recording(
        conversation_id=conversation.id,
        position=position,
        audio_key=audio_key,
        content_type=content_type,
    )
    db.add(recording)
    db.commit()
    db.refresh(recording)
    return recording


def count_recordings(db: Session, conversation_id: int) -> int:
    """その会話に届いている録音の本数を返す（REC-39 の判定に使う）。"""
    count = db.scalar(
        select(func.count())
        .select_from(Recording)
        .where(Recording.conversation_id == conversation_id)
    )
    return count or 0
