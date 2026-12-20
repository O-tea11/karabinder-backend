"""所属の変更を 2 台の端末が同時に行ったときのテスト（PSN-36）。

このファイルだけ db_session フィクスチャを使わない理由:
    db_session は「1 つのトランザクションの中でテストを走らせ、最後に巻き戻す」
    仕組みなので、本当に別のトランザクションを 2 本走らせられない。
    ロックが効いているかどうかは、別々の接続から同時に触らないと分からないため、
    ここでは本物の接続を自分で 2 本開き、後片付けも自分で行う。

後片付け:
    作ったユーザーを消すと、その人物も名刺も DB のカスケードで消える（PSN-13）。
    テストが落ちても消えるように try / finally に入れてある。
"""

import threading
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from sqlalchemy import delete, select, update

from app.crud.person import CardVanishedError, move_card_to_person
from app.db.engine import SessionLocal
from app.models.card import Card
from app.models.person import Person
from app.models.user import User

# 他のテストのデータと混ざらないよう、明らかに使われないドメインにする
_PROBE_EMAIL = "zz-concurrency-probe@example.invalid"


@dataclass(frozen=True)
class _Fixture:
    """同時操作のテストで使う ID のまとまり。"""

    user_id: int
    emptying_person_id: int
    destination_person_id: int
    staying_card_id: int
    incoming_card_id: int


@pytest.fixture
def committed_rows() -> Iterator[_Fixture]:
    """本物のトランザクションで確定した、人物 3 人と名刺 2 枚を用意する。

    人物 P … 名刺 A が 1 枚だけ属している（この人物が空になりうる）
    人物 Q … 名刺 A の移動先
    人物 R … 名刺 C が属している（名刺 C は P へ移ってくる）
    """
    with SessionLocal() as setup:
        setup.execute(delete(User).where(User.email == _PROBE_EMAIL))
        user = User(email=_PROBE_EMAIL, hashed_password="dummy-not-a-real-hash")
        setup.add(user)
        setup.flush()
        emptying, destination, other = (
            Person(owner_id=user.id),
            Person(owner_id=user.id),
            Person(owner_id=user.id),
        )
        setup.add_all([emptying, destination, other])
        setup.flush()
        staying = Card(name="名刺 A", owner_id=user.id, person_id=emptying.id)
        incoming = Card(name="名刺 C", owner_id=user.id, person_id=other.id)
        setup.add_all([staying, incoming])
        setup.commit()
        fixture = _Fixture(
            user_id=user.id,
            emptying_person_id=emptying.id,
            destination_person_id=destination.id,
            staying_card_id=staying.id,
            incoming_card_id=incoming.id,
        )

    try:
        yield fixture
    finally:
        with SessionLocal() as cleanup:
            cleanup.execute(delete(User).where(User.id == fixture.user_id))
            cleanup.commit()


def test_moving_a_card_into_an_emptying_person_does_not_delete_it(
    committed_rows: _Fixture,
) -> None:
    """同時に「出ていく」と「入ってくる」が起きても、入ってきた名刺が消えない。

    何が起きうるか（ロックが無い場合）:
        端末 B が名刺 C を人物 P へ移す UPDATE を発行し、まだ commit していない。
        端末 A が人物 P から名刺 A を出す。P に残る名刺を数えると、B の変更は
        見えないので 0 枚。P を削除する DELETE を発行すると、B の外部キーの
        ロックで待たされ、B の commit 後に削除が通る。
        cards.person_id は ON DELETE CASCADE なので、**入ってきたばかりの
        名刺 C が会話記録ごと消える**。

    したがって、「残りを数える」前に人物の行をロックしておく必要がある。
    """
    update_issued = threading.Event()

    def move_the_other_card_in() -> None:
        """端末 B。UPDATE を出してから少し待って commit する。"""
        with SessionLocal() as session_b:
            session_b.execute(
                update(Card)
                .where(Card.id == committed_rows.incoming_card_id)
                .values(person_id=committed_rows.emptying_person_id)
            )
            update_issued.set()
            # 端末 A が「残りを数える」ところへ入るまで待ってから確定する
            threading.Event().wait(0.6)
            session_b.commit()

    device_b = threading.Thread(target=move_the_other_card_in)
    device_b.start()
    try:
        assert update_issued.wait(5), "端末 B の UPDATE が発行されなかった"
        with SessionLocal() as session_a:
            card = session_a.get(Card, committed_rows.staying_card_id)
            assert card is not None
            move_card_to_person(
                session_a,
                card,
                expected_person_id=committed_rows.emptying_person_id,
                person_id=committed_rows.destination_person_id,
            )
    finally:
        device_b.join(timeout=10)
        assert not device_b.is_alive(), "端末 B が終わらなかった（ロック待ちで固まっている）"

    with SessionLocal() as check:
        incoming = check.get(Card, committed_rows.incoming_card_id)
        assert incoming is not None, "入ってきた名刺が人物ごと巻き添えで消えている"
        assert incoming.person_id == committed_rows.emptying_person_id
        # 名刺が残っているなら、その人物も残っていなければならない（PSN-06）
        assert check.get(Person, committed_rows.emptying_person_id) is not None, (
            "名刺が属している人物が消えている"
        )


def test_a_person_that_really_emptied_is_still_deleted(committed_rows: _Fixture) -> None:
    """ロックを足しても、本当に空になった人物は消える（PSN-35 が死んでいないこと）。"""
    with SessionLocal() as session:
        card = session.get(Card, committed_rows.staying_card_id)
        assert card is not None
        move_card_to_person(
            session,
            card,
            expected_person_id=committed_rows.emptying_person_id,
            person_id=committed_rows.destination_person_id,
        )

    with SessionLocal() as check:
        assert check.get(Person, committed_rows.emptying_person_id) is None
        assert (
            check.scalar(select(Card.person_id).where(Card.id == committed_rows.staying_card_id))
            == committed_rows.destination_person_id
        )


def test_moving_a_card_deleted_on_another_device_is_not_a_server_error(
    committed_rows: _Fixture,
) -> None:
    """別の端末が名刺を消したあとに所属を変えようとしても、500 にならない（PSN-30 ①）。

    「スマホで消して、タブレットでまとめる」は普通に起きる順番。
    名刺が無いことを表す例外を投げ、route が 404 に翻訳する。
    """
    with SessionLocal() as session_a:
        card = session_a.get(Card, committed_rows.staying_card_id)
        assert card is not None

        with SessionLocal() as session_b:
            session_b.execute(delete(Card).where(Card.id == committed_rows.staying_card_id))
            session_b.commit()

        with pytest.raises(CardVanishedError):
            move_card_to_person(
                session_a,
                card,
                expected_person_id=committed_rows.emptying_person_id,
                person_id=committed_rows.destination_person_id,
            )
