"""参加者の更新を 2 台の端末が同時に行ったときのテスト（PART-28、T-25）。

このファイルだけ db_session フィクスチャを使わない理由:
    db_session は「1 つのトランザクションの中でテストを走らせ、最後に巻き戻す」
    仕組みなので、本当に別のトランザクションを 2 本走らせられない。
    「もう一方が commit した結果を読み直しているか」は、別々の接続から
    触らないと分からないため、ここでは本物の接続を自分で開く
    （tests/test_card_person_concurrency.py と同じ考え方）。

後片付け:
    作ったユーザーを消すと、名刺・人物・会話・参加関係は DB のカスケードで消える。
    テストが落ちても消えるように try / finally に入れてある。
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete

from app.crud.participant import (
    ParticipantsMismatchError,
    add_participant,
    participant_card_ids,
    set_participants,
)
from app.db.engine import SessionLocal
from app.models.card import Card
from app.models.conversation import Conversation
from app.models.person import Person
from app.models.user import User

# 他のテストのデータと混ざらないよう、明らかに使われないドメインにする
_PROBE_EMAIL = "zz-participants-probe@example.invalid"


@dataclass(frozen=True)
class _Fixture:
    """同時操作のテストで使う ID のまとまり。"""

    user_id: int
    conversation_id: int
    first_card_id: int
    second_card_id: int
    third_card_id: int


@pytest.fixture
def committed_rows() -> Iterator[_Fixture]:
    """本物のトランザクションで確定した、名刺 3 枚と会話 1 件を用意する。

    会話には名刺 1 枚だけが参加している状態から始める。
    """
    with SessionLocal() as setup:
        setup.execute(delete(User).where(User.email == _PROBE_EMAIL))
        user = User(email=_PROBE_EMAIL, hashed_password="dummy-not-a-real-hash")
        setup.add(user)
        setup.flush()
        person = Person(owner_id=user.id)
        setup.add(person)
        setup.flush()
        cards = [Card(name=f"名刺 {i}", owner_id=user.id, person_id=person.id) for i in range(3)]
        setup.add_all(cards)
        conversation = Conversation(owner_id=user.id, met_at=datetime(2026, 12, 15, tzinfo=UTC))
        setup.add(conversation)
        setup.flush()
        add_participant(setup, conversation_id=conversation.id, card_id=cards[0].id)
        setup.commit()
        fixture = _Fixture(
            user_id=user.id,
            conversation_id=conversation.id,
            first_card_id=cards[0].id,
            second_card_id=cards[1].id,
            third_card_id=cards[2].id,
        )

    try:
        yield fixture
    finally:
        with SessionLocal() as cleanup:
            cleanup.execute(delete(User).where(User.id == fixture.user_id))
            cleanup.commit()


def test_the_second_device_gets_a_mismatch(committed_rows: _Fixture) -> None:
    """先に変えた方が残り、古い集合を前提にした方は 409 になること（T-25）。

    何が起きうるか（ロックと読み直しが無い場合）:
        端末 A と端末 B が、どちらも「参加者は名刺 0 だけ」と思っている。
        A が「名刺 0 と 1」にする。B は自分が読んだ集合のまま
        「名刺 0 と 2」を送る。照合を省く（または読み込み済みの値で照合する）と、
        B の更新が通って A の追加が黙って消える。

        set_participants は会話の行を FOR NO KEY UPDATE でロックしてから
        DB の現在の参加者を読み直すので、B は A の結果を見て照合に失敗する。

    このテストで確かめられないこと:
        ここでは A が commit したあとに B が送っている。読み直しさえしていれば
        （ロックが無くても）B は新しい集合を読めるので、これはロックの証明ではない。
        ロックが要るのは「2 台が同時に照合してから、どちらも書き込む」場合で、
        それを狙って再現するには、どちらかを途中で止める必要がある
        （tests/test_card_person_concurrency.py のようにスレッドを使う）。
        ここでは「読み込み済みの古い値で照合していない」ことまでを確かめる。
    """
    with SessionLocal() as first_device, SessionLocal() as second_device:
        conversation_for_first = first_device.get_one(Conversation, committed_rows.conversation_id)
        # 端末 B は、A が変える前の状態でこの会話を読んでいる
        conversation_for_second = second_device.get_one(
            Conversation, committed_rows.conversation_id
        )

        set_participants(
            first_device,
            conversation_for_first,
            expected_card_ids={committed_rows.first_card_id},
            card_ids={committed_rows.first_card_id, committed_rows.second_card_id},
        )

        with pytest.raises(ParticipantsMismatchError):
            set_participants(
                second_device,
                conversation_for_second,
                expected_card_ids={committed_rows.first_card_id},
                card_ids={committed_rows.first_card_id, committed_rows.third_card_id},
            )

    # 先に入った変更だけが残る
    with SessionLocal() as check:
        assert participant_card_ids(check, committed_rows.conversation_id) == sorted(
            [committed_rows.first_card_id, committed_rows.second_card_id]
        )
