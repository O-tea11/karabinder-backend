"""db_session フィクスチャが「空の DB」を渡していることの確認。

なぜこのテストがあるのか:
    テストは本物の PostgreSQL に接続するため、開発中に /docs から登録した
    データが混ざると、実装は正しいのにテストが落ちる（PR #44 で実際に起きた）。
    conftest.py はそれを防ぐために、トランザクションの中で全テーブルを
    空にしてからテストに渡している。

    その約束をテストの形で書き残しておく。約束が壊れると、
    件数を確かめるテストが「自分の環境だけ落ちる」状態になり、
    原因が分かりにくい。

このテストの限界:
    DB に何も無い環境（CI など）では、空にする処理を消しても通ってしまう。
    手元に名刺を 1 件でも登録してあれば落ちるので、
    「開発者の環境で気づける」ための防壁になる。
"""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.card import Card
from app.models.conversation import Conversation
from app.models.user import User


def test_db_session_starts_empty(db_session: Session) -> None:
    """テストの開始時点で、主なテーブルが空であること。"""
    for model in (Conversation, Card, User):
        count = db_session.scalar(select(func.count()).select_from(model))
        assert count == 0, f"{model.__tablename__} が空ではない"


def test_rollback_inside_a_test_keeps_the_database_empty(db_session: Session) -> None:
    """テストの中で rollback しても、空の状態が保たれること。

    IntegrityError を確かめるテストは、失敗した flush のあとに
    セッションを使えるようにするため rollback を呼ぶ
    （tests/test_conversations_model.py）。

    join_transaction_mode="create_savepoint" では Session の rollback が
    「SAVEPOINT まで戻す」動きになるため、空にした DELETE より前に
    戻ってしまうと、開発中のデータがテストから見えるようになる。
    conftest 側で空にした直後に commit（= SAVEPOINT の解放）を
    しているので、そうならない。
    """
    db_session.rollback()

    assert db_session.scalar(select(func.count()).select_from(Card)) == 0
