"""worker を起動する（JOB-08、JOB-09）。

    uv run python -m app.workers

Ctrl+C で止まる（実行中のジョブが終わるのを待ってから止まる）。

SimpleWorker を使う理由（docs/08-job-queue.md §4）:
    - RQ 既定の Worker はジョブのたびに fork で子プロセスを作るため、Windows では動かない。
      SimpleWorker は自分のプロセスの中で実行するので、どの OS でも同じコマンドで動く
    - OCR や文字起こしのモデルを一度読み込めば、次のジョブでも使い回せる
"""

from rq import SimpleWorker

from app.core.config import get_settings
from app.workers.queue import get_queue, get_redis


def main() -> None:
    settings = get_settings()
    queue = get_queue(settings)
    # REDIS_URL は表示しない。本番ではパスワードを含むことがあり、ログに残ると漏れるため
    print(f"worker を起動します（キュー: {queue.name}）")
    SimpleWorker([queue], connection=get_redis(settings)).work()


if __name__ == "__main__":
    main()
