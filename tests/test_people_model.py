"""人物（people テーブル）と名刺の結び付きの、DB 側のテスト。

仕様書 docs/specs/people.md の PSN-02・PSN-11〜PSN-13・PSN-21 に対応する。

API を通さず db_session を直接使う理由:
    ここで確かめたいのは「アプリが気を付けていること」ではなく
    「DB が必ず守ること」（NOT NULL・外部キー・ON DELETE CASCADE）だから。
    アプリ側の確認を書き忘れても DB が弾く、という最後の砦を確かめる。
"""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.card import Card
from app.models.person import Person
from app.models.user import User
from tests.auth_helpers import LoggedInUser, log_in_new_user


@pytest.fixture
def other(client: TestClient) -> LoggedInUser:
    return log_in_new_user(client, "other@example.com")


def _new_person(db_session: Session, owner_id: int) -> Person:
    """人物を 1 人作って ID を確定させる（この時点では名刺 0 枚）。"""
    person = Person(owner_id=owner_id)
    db_session.add(person)
    db_session.flush()
    return person


def test_card_requires_person(db_session: Session, logged_in_user: LoggedInUser) -> None:
    """PSN-11: person_id を持たない名刺は DB が拒否する（NOT NULL）。

    名刺は必ずどれか 1 人に属する（PSN-02）。所属の無い名刺ができると、
    GET /people/{id} からも GET /cards からも辿れない行が残ってしまう。
    """
    db_session.add(Card(name="山田太郎", owner_id=logged_in_user.id))

    with pytest.raises(IntegrityError):
        db_session.flush()

    # 失敗した flush のあとはセッションが使えないため巻き戻す
    # （tests/test_conversations_model.py と同じ書き方）
    db_session.rollback()


def test_person_cards_are_ordered_by_captured_at(
    db_session: Session, logged_in_user: LoggedInUser
) -> None:
    """PSN-21: 撮影日時（未設定なら登録日時）の降順、同じ日時なら id の降順。

    登録順と期待する順番をわざとずらしてある:
        並び替えを書き忘れて「id の降順」になっているだけの実装を、
        このテストが通してしまわないようにするため。
    """
    person = _new_person(db_session, logged_in_user.id)

    # created_at は DB の now() が入る。PostgreSQL の now() は
    # トランザクション開始時刻なので、撮影日時を持たない 2 枚は同じ値になり、
    # 「同じ日時なら id の降順」を確かめられる
    older = Card(
        name="古い撮影",
        owner_id=logged_in_user.id,
        person_id=person.id,
        captured_at=datetime(2026, 12, 3, tzinfo=UTC),
    )
    oldest = Card(
        name="もっと古い撮影",
        owner_id=logged_in_user.id,
        person_id=person.id,
        captured_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    undated_first = Card(name="撮影日時なし 1", owner_id=logged_in_user.id, person_id=person.id)
    undated_second = Card(name="撮影日時なし 2", owner_id=logged_in_user.id, person_id=person.id)
    db_session.add_all([older, oldest, undated_first, undated_second])
    db_session.flush()

    # 関係を DB から読み直させる（add しただけの並びではなく order_by を確かめたい）
    db_session.expire_all()
    reloaded = db_session.get(Person, person.id)
    assert reloaded is not None

    assert [card.id for card in reloaded.cards] == [
        undated_second.id,
        undated_first.id,
        older.id,
        oldest.id,
    ]


def test_deleting_user_deletes_their_people(
    db_session: Session, logged_in_user: LoggedInUser, other: LoggedInUser
) -> None:
    """PSN-13: ユーザーを消すと、そのユーザーの人物も DB が消す。他人の人物は残る。

    ORM の db.delete(user) ではなく DELETE 文で消すのは、SQLAlchemy ではなく
    DB の ON DELETE CASCADE が働いていることを確かめるため
    （tests/test_cards_owner.py の CARD-51 と同じ書き方）。
    """
    _new_person(db_session, logged_in_user.id)
    _new_person(db_session, logged_in_user.id)
    theirs = _new_person(db_session, other.id)

    db_session.execute(delete(User).where(User.id == logged_in_user.id))
    db_session.flush()
    db_session.expire_all()

    remaining = db_session.scalars(select(Person.id)).all()
    assert list(remaining) == [theirs.id]


def test_deleting_person_deletes_its_cards(
    db_session: Session, logged_in_user: LoggedInUser
) -> None:
    """PSN-12 の裏側: 人物を消すと、その名刺も DB が消す（ON DELETE CASCADE）。

    所属の変更で空になった人物を消すとき（PSN-35）に名刺が道連れにならないよう、
    アプリ側は「名刺を移してから人物を消す」順で書く。この CASCADE は、
    人物を直接消したときに所属の無い名刺が残らないための保険。
    """
    person = _new_person(db_session, logged_in_user.id)
    kept_person = _new_person(db_session, logged_in_user.id)
    db_session.add(Card(name="消える名刺", owner_id=logged_in_user.id, person_id=person.id))
    kept = Card(name="残る名刺", owner_id=logged_in_user.id, person_id=kept_person.id)
    db_session.add(kept)
    db_session.flush()

    db_session.execute(delete(Person).where(Person.id == person.id))
    db_session.flush()
    db_session.expire_all()

    remaining = db_session.scalars(select(Card.id)).all()
    assert list(remaining) == [kept.id]
