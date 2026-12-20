"""会話の録音（recordings）の DB 操作。

仕様は docs/specs/conversation-notes-recordings.md 第 4 章。
"""

from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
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


def reserve_recording(
    db: Session,
    conversation: Conversation,
    *,
    position: int,
    audio_key: str,
    content_type: str,
) -> Recording:
    """録音 1 本の行を先に作る（REC-30・REC-34）。

    ストレージへ保存する**前**に呼ぶ理由（セルフレビューで気づいた）:
        保存してから位置を確かめると、埋まっている位置へ別のキーで送られたときに、
        409 を返しながら先に入っていた録音の音声を上書きしてしまう。
        保存先のキーは位置ごとに決まる（REC-11）ので、同じ場所に別の音声が書かれる。
        先に行を作れば、その位置が使えるかどうかが決まってから保存できる。

    「確かめてから入れる」ではなく、一意制約に任せる理由:
        SELECT で確かめてから INSERT する書き方だと、同じ位置へ同時に送られたときに
        両方が「空いている」と判断し、片方が一意制約の違反で 500 になる。
        入れてみて、ぶつかったら PositionTakenError にすれば、
        同時でも片方だけが通る（タグの TAG-15 と同じ考え方）。

    commit する理由:
        位置を押さえたことを他のリクエストから見えるようにする。
        このあとストレージへの保存に失敗したら、呼び出し側が
        discard_recording で取り消す。
    """
    recording = Recording(
        conversation_id=conversation.id,
        position=position,
        audio_key=audio_key,
        content_type=content_type,
    )
    db.add(recording)
    try:
        db.commit()
    except IntegrityError as error:
        db.rollback()
        raise PositionTakenError from error
    db.refresh(recording)
    return recording


def discard_recording(db: Session, recording: Recording) -> None:
    """押さえた行を取り消す（ストレージへの保存に失敗したとき）。

    残したままにしない理由:
        行だけがあって音声が無い録音になる。取得すると 404 になり、
        その位置は埋まったままなので送り直しもできない。
    """
    db.rollback()
    db.delete(recording)
    db.commit()


def count_recordings(db: Session, conversation_id: int) -> int:
    """その会話に届いている録音の本数を返す（REC-39 の判定に使う）。"""
    count = db.scalar(
        select(func.count())
        .select_from(Recording)
        .where(Recording.conversation_id == conversation_id)
    )
    return count or 0
