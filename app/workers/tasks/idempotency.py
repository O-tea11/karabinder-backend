"""保持期間を過ぎた冪等キーを消す後片付け（#68。IDEM-22）。

仕様は docs/specs/idempotency.md §4.3、理由は docs/28-idempotency.md。

ジョブにしている理由:
    リクエストの中で消すと、登録のたびに削除の SQL が走る（登録が遅くなる）。
    1 日に 1 回ほど、まとめて消せば足りる処理なので、API から切り離す。

手で試す:
    uv run python -m app.workers.tasks.idempotency          （その場で消す）
    uv run python -m app.workers.tasks.idempotency <ユーザーID>  （ジョブとして積む）
"""

import logging
import sys

from app.crud.idempotency import purge_expired
from app.db.engine import SessionLocal

logger = logging.getLogger(__name__)


def purge_idempotency_keys() -> str:
    """保持期間（30 日）を過ぎたキーを消す。消した件数を文字列で返す。

    文字列を返す理由:
        RQ はジョブの戻り値を Redis に残す（JOB-11）。件数だけを返し、
        キーの値や対象の ID は返さない（残す必要が無く、個人情報に繋がる値を
        キューに置かないため）。

    持ち主ごとに分けない理由:
        消す条件は日時だけで、誰のキーかに関係しない。1 文で済む。
    """
    with SessionLocal() as db:
        deleted = purge_expired(db)
    logger.info("期限切れの冪等キーを消しました: %d 件", deleted)
    return f"{deleted} 件を削除しました"


if __name__ == "__main__":
    if len(sys.argv) < 2:
        # 引数が無ければ、その場で実行する（cron や手作業から使う）
        print(purge_idempotency_keys())
    else:
        # import をここに書く理由は app/workers/tasks/ping.py と同じ
        from app.workers.queue import enqueue
        from app.workers.tasks.idempotency import (
            purge_idempotency_keys as importable_purge,
        )

        owner_id = int(sys.argv[1])
        job = enqueue(importable_purge, user_id=owner_id)
        print(f"ジョブを積みました: {job.id}（ユーザー ID {owner_id}）")
