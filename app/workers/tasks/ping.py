"""動作確認用のサンプルのジョブ（JOB-07）。

ジョブキューの仕組み（積む → worker が実行 → GET /jobs/{id} で状態を見る）を、
重い処理なしで確かめるためのもの。

手で試す:
    uv run python -m app.workers.tasks.ping <ユーザーID> [メッセージ]
    → 表示されたジョブ ID を、そのユーザーでログインして GET /jobs/{id} で確かめる
"""

import sys


def ping(message: str) -> str:
    """受け取ったメッセージに "pong: " を付けて返す。"""
    return f"pong: {message}"


if __name__ == "__main__":
    # import をここに書く理由: ジョブとして worker から ping を import するときに、
    # キューの準備（Redis への接続など）まで読み込まないようにするため
    from app.workers.queue import enqueue

    if len(sys.argv) < 2:
        sys.exit("使い方: uv run python -m app.workers.tasks.ping <ユーザーID> [メッセージ]")
    owner_id = int(sys.argv[1])
    text = sys.argv[2] if len(sys.argv) > 2 else "hello"
    # python -m で実行すると、このファイルは __main__ という名前のモジュールになる。
    # そのまま ping を積むと worker が「__main__.ping」を探して失敗するので、
    # 本来の名前（app.workers.tasks.ping.ping）で import し直したものを積む
    from app.workers.tasks.ping import ping as importable_ping

    job = enqueue(importable_ping, text, user_id=owner_id)
    print(f"ジョブを積みました: {job.id}（ユーザー ID {owner_id}）")
