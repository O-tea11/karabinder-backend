"""リクエストごとに DB セッションを用意し、終了時に必ず閉じる仕組み。

FastAPI の Depends と組み合わせて使う。
"""

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.db.engine import SessionLocal


def get_db() -> Iterator[Session]:
    """DB セッションを作って渡し、処理後に必ず閉じる。

    yield を使う理由:
        FastAPI は yield より前を「リクエスト処理の前」に実行し、
        yield より後ろを「レスポンスを返した後」に実行する。
        つまり前処理・後片付けを 1 つの関数に書ける（contextmanager と同じ考え方）。

    なぜ閉じる必要があるのか:
        Session を閉じると、使っていた接続がプールに返却される。
        閉じ忘れると接続が返ってこず、やがてプールが枯渇して
        「接続が取得できない」とアプリ全体が止まる（接続リーク）。
        各エンドポイントで try/finally を書く代わりに、
        この 1 箇所に集約している。

    commit をここでしない理由:
        「どこまでを 1 つのトランザクションにするか」は処理ごとに違う。
        ここで自動 commit すると、途中で失敗しても前半だけ保存される
        中途半端な状態が起きうる。commit は crud 層か呼び出し側で明示的に行う。
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# エンドポイントの引数で使う型エイリアス。
#   def list_cards(db: DbSession) -> ...:
# と書くだけで、セッションの生成と後片付けが行われる。
DbSession = Annotated[Session, Depends(get_db)]
