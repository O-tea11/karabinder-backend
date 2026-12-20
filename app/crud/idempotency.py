"""再送の判定に使うキー（idempotency_keys）の DB 操作。

仕様は docs/specs/idempotency.md、理由は docs/28-idempotency.md。
"""

from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.idempotency_key import IdempotencyKey

# キーを覚えておく期間（IDEM-20）。
# 30 日にしている理由は学習ドキュメント（端末が未送信のデータを持ち続ける上限）
RETENTION = timedelta(days=30)


class ClaimResult(StrEnum):
    """キーを確保しようとした結果（IDEM-11 の判定）。

    StrEnum にしている理由:
        route の分岐で使うだけでなく、ログやテストの失敗メッセージに
        そのまま出したときに読める値にしておく（DraftPurpose と同じ）。
    """

    CLAIMED = "claimed"
    """このリクエストが初回。処理を進めてよい。"""

    COMPLETED = "completed"
    """同じ操作が完了済み。初回の結果を返す（IDEM-16）。"""

    IN_PROGRESS = "in_progress"
    """同じキーの処理が進行中。409 を返す（IDEM-09）。"""

    MISMATCH = "mismatch"
    """同じキーだが、method・path・入力のどれかが違う。409 を返す（IDEM-11）。"""


def _expires_before() -> datetime:
    """この日時より前に受け付けた行は、無いものとして扱う（IDEM-21）。"""
    return datetime.now(UTC) - RETENTION


def claim(
    db: Session,
    *,
    owner_id: int,
    key: str,
    method: str,
    path: str,
    request_hash: str,
) -> tuple[ClaimResult, IdempotencyKey | None]:
    """キーを確保する。(結果, 既にあった行) を返す。

    INSERT ... ON CONFLICT DO NOTHING にする理由（IDEM-15）:
        「探して無ければ作る」の 2 段に分けると、同じキーの 2 件が同時に来たときに
        両方が「無い」と判断して両方が処理を始める。1 文で入れてみて、
        一意制約にぶつかった方だけが「もう誰かが始めている」と分かる形にする
        （タグの TAG-15 と同じ）。

    commit する理由:
        確保したことを他のリクエストから見えるようにしないと、
        同時に来た 2 件目が「処理中」を見つけられない。
        このあとの登録処理が失敗したら release で消す（IDEM-18）。

    期限切れの扱い（IDEM-21）:
        30 日より前の行は無いものとして扱う。ぶつかった行が期限切れなら、
        その行を作り直して（消して入れ直して）初回として進める。
    """
    inserted = db.scalar(
        insert(IdempotencyKey)
        .values(
            owner_id=owner_id,
            key=key,
            method=method,
            path=path,
            request_hash=request_hash,
        )
        .on_conflict_do_nothing(index_elements=[IdempotencyKey.owner_id, IdempotencyKey.key])
        .returning(IdempotencyKey.id)
    )
    if inserted is not None:
        db.commit()
        return ClaimResult.CLAIMED, None

    # ぶつかった。既にある行を読んで、どう扱うかを決める
    existing = db.scalars(
        select(IdempotencyKey).where(IdempotencyKey.owner_id == owner_id, IdempotencyKey.key == key)
    ).one()

    if existing.created_at < _expires_before():
        # 期限切れ。消して入れ直し、初回として進める
        db.delete(existing)
        db.flush()
        db.add(
            IdempotencyKey(
                owner_id=owner_id,
                key=key,
                method=method,
                path=path,
                request_hash=request_hash,
            )
        )
        db.commit()
        return ClaimResult.CLAIMED, None

    if existing.method != method or existing.path != path or existing.request_hash != request_hash:
        return ClaimResult.MISMATCH, existing

    if existing.completed_at is None:
        return ClaimResult.IN_PROGRESS, existing

    return ClaimResult.COMPLETED, existing


def complete(
    db: Session,
    *,
    owner_id: int,
    key: str,
    resource_kind: str,
    resource_id: int,
    response_status: int,
) -> None:
    """登録が終わったことを記録する（IDEM-09）。

    作られたものの ID だけを残す理由（IDEM-08）:
        再送されたときは、この ID から今の状態を読み直して返す。
        応答の本文をそのまま持つと、文字起こしや画像を二重に持つことになる。
    """
    row = db.scalars(
        select(IdempotencyKey).where(IdempotencyKey.owner_id == owner_id, IdempotencyKey.key == key)
    ).one()
    row.resource_kind = resource_kind
    row.resource_id = resource_id
    row.response_status = response_status
    row.completed_at = func.now()
    db.commit()


def release(db: Session, *, owner_id: int, key: str) -> None:
    """確保したキーを手放す（IDEM-18）。

    いつ呼ぶか:
        登録の処理が失敗したとき（例外・保存先に繋がらない 503）。
        行を残したままにすると、同じキーでの再試行が「処理中」や
        「完了済み（でも何も作られていない）」になり、永久に登録できなくなる。

    rollback してから消す理由:
        失敗した処理の途中でセッションが使えなくなっていることがある。
        巻き戻してから、この行だけを消す。
    """
    db.rollback()
    db.execute(
        delete(IdempotencyKey).where(IdempotencyKey.owner_id == owner_id, IdempotencyKey.key == key)
    )
    db.commit()


def purge_expired(db: Session) -> int:
    """保持期間を過ぎた行を消す（IDEM-22）。消した件数を返す。

    必要な理由:
        キーは登録のたびに 1 行増える。消さないと、使われなくなった行が
        溜まり続ける（容量と、後片付けの手間が増える）。

    期限切れの行を claim が作り直すのに、別に消す理由:
        作り直されるのは「同じキーがもう一度送られた」行だけ。
        二度と来ないキーの方が多いので、まとめて消す道が要る。
    """
    result = db.execute(delete(IdempotencyKey).where(IdempotencyKey.created_at < _expires_before()))
    db.commit()
    deleted: int = result.rowcount  # type: ignore[attr-defined]
    return deleted
