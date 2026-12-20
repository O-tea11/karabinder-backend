"""会話記録（conversations テーブル）のモデルのテスト。

Issue #11 の完了条件と、仕様書 docs/specs/conversations.md の CONV-01〜CONV-08 を確認する。
    - Conversation モデルと conversations テーブルがある
    - Card.conversations と Conversation.participants で互いにたどれる
    - 名刺を削除しても会話記録は残り、参加関係だけが消える

#67 で変わった点（docs/specs/conversation-participants.md）:
    会話は名刺 1 枚にひもづく形（conversations.card_id）から、
    参加者の表（conversation_participants）を経由する多対多になった。
    持ち主は会話が自分で持つ（owner_id。PART-06）。
    名刺を削除しても会話は消さない（PART-12）ので、
    「消える」ことを確かめていたテストは「残る」ことの確認に変えた。

API はまだ無い（Issue #12）ので、モデルと DB の層だけを確かめる。
そのため client ではなく db_session を使う。
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.card import Card
from app.models.conversation import Conversation
from app.models.conversation_participant import ConversationParticipant
from app.models.person import Person
from app.models.user import User


@pytest.fixture
def card(db_session: Session) -> Card:
    """会話記録をひもづける名刺を 1 枚用意する。

    名刺には持ち主（owner_id）が必須なので、ユーザーも作る。
    ログインは通らない（API を呼ばないため）ので、DB に直接入れている。
    hashed_password にダミーの値を入れているのは、
    このテストが認証の流れを確かめるものではないため。
    """
    user = User(email="owner@example.com", hashed_password="dummy-not-a-real-hash")
    db_session.add(user)
    db_session.flush()

    # 名刺は必ずどれか 1 人に属するので、人物も作る（docs/specs/people.md PSN-11）
    person = Person(owner_id=user.id)
    db_session.add(person)
    db_session.flush()

    card = Card(name="山田太郎", owner_id=user.id, person_id=person.id)
    db_session.add(card)
    db_session.flush()
    return card


def _conversation(card: Card, *, met_at: datetime, **fields: object) -> Conversation:
    """会話記録を 1 件作る（まだ DB には入れない）。

    #67 から card_id ではなく owner_id を持つ（PART-06）。
    名刺との結び付きは、保存後に _link で参加者の表に入れる。
    """
    return Conversation(owner_id=card.owner_id, met_at=met_at, **fields)


def _link(db_session: Session, conversation: Conversation, card: Card) -> None:
    """会話に名刺を参加者として足す（PART-01）。

    会話の INSERT（flush）のあとに呼ぶ:
        参加者の行には会話の id が要るので、採番が済んでいる必要がある。
    """
    db_session.add(ConversationParticipant(conversation_id=conversation.id, card_id=card.id))
    db_session.flush()


def test_create_conversation_with_all_columns(db_session: Session, card: Card) -> None:
    """全項目を入れて保存し、読み直せること。"""
    met_at = datetime(2026, 12, 8, 10, 30, tzinfo=UTC)
    conversation = Conversation(
        owner_id=card.owner_id,
        met_at=met_at,
        event_name="◯◯展示会",
        audio_key="conversations/1/audio",
        transcript="本日はありがとうございました。……",
        summary="新しい在庫管理の仕組みを探している",
    )
    db_session.add(conversation)
    db_session.flush()
    _link(db_session, conversation, card)

    # 識別マップ（キャッシュ）を捨てて、DB から読み直させる
    db_session.expire_all()
    saved = db_session.get(Conversation, conversation.id)

    assert saved is not None
    # 互換の card_id はモデルではなく出力スキーマが組み立てる（PART-35）。
    # モデルが持つのは参加名刺の ID だけ
    assert saved.participant_card_ids == [card.id]
    assert saved.met_at == met_at
    assert saved.event_name == "◯◯展示会"
    assert saved.audio_key == "conversations/1/audio"
    assert saved.transcript == "本日はありがとうございました。……"
    assert saved.summary == "新しい在庫管理の仕組みを探している"
    # created_at と updated_at は DB が入れる
    assert saved.created_at is not None
    assert saved.updated_at is not None


def test_create_conversation_with_only_required_columns(db_session: Session, card: Card) -> None:
    """owner_id と met_at だけで保存できること（他の項目は任意）。

    録音を始めた時点では、文字起こしも要約もまだ無い。
    その状態で記録を作れなければ、処理の途中の状態を保存できなくなる。
    """
    conversation = _conversation(card, met_at=datetime(2026, 12, 8, 10, 30, tzinfo=UTC))
    db_session.add(conversation)
    db_session.flush()

    db_session.expire_all()
    saved = db_session.get(Conversation, conversation.id)

    assert saved is not None
    assert saved.event_name is None
    assert saved.audio_key is None
    assert saved.transcript is None
    assert saved.summary is None


def test_met_at_keeps_the_same_instant(db_session: Session, card: Card) -> None:
    """met_at に渡した時刻が、同じ瞬間を指す値として保存されること。

    列は timestamptz なので、+09:00 で渡しても UTC で渡しても
    同じ瞬間になる。表記は DB セッションのタイムゾーン設定で変わるため、
    文字列ではなく datetime として比べる（docs/specs/cards.md CARD-12 と同じ考え方）。
    """
    jst = datetime.fromisoformat("2026-12-08T10:30:00+09:00")
    conversation = _conversation(card, met_at=jst)
    db_session.add(conversation)
    db_session.flush()

    db_session.expire_all()
    saved = db_session.get(Conversation, conversation.id)

    assert saved is not None
    assert saved.met_at == jst
    assert saved.met_at == datetime.fromisoformat("2026-12-08T01:30:00+00:00")


def test_long_transcript_is_not_truncated(db_session: Session, card: Card) -> None:
    """長い文字起こしがそのまま保存されること。

    transcript と summary を String(n) ではなく Text にしている理由の確認。
    1 時間の会話は数万文字になりうるので、上限を決めると
    「長い会話は保存できない」ことになる。
    """
    long_text = "あ" * 100_000

    conversation = _conversation(card, met_at=datetime(2026, 12, 8, tzinfo=UTC))
    conversation.transcript = long_text
    db_session.add(conversation)
    db_session.flush()

    db_session.expire_all()
    saved = db_session.get(Conversation, conversation.id)

    assert saved is not None
    assert saved.transcript is not None
    assert len(saved.transcript) == 100_000


def test_card_and_conversation_reference_each_other(db_session: Session, card: Card) -> None:
    """Card.conversations と Conversation.participants で互いにたどれること（PART-16）。

    DB の外部キーだけでは、Python のオブジェクトは互いを知らない。
    secondary で中間テーブルを指定することで、
    どちらの側からも相手を読めるようになる。
    """
    conversation = _conversation(
        card, met_at=datetime(2026, 12, 8, 10, 30, tzinfo=UTC), event_name="◯◯展示会"
    )
    db_session.add(conversation)
    db_session.flush()
    _link(db_session, conversation, card)
    db_session.expire_all()

    # 名刺 → 会話記録
    saved_card = db_session.get(Card, card.id)
    assert saved_card is not None
    assert [c.event_name for c in saved_card.conversations] == ["◯◯展示会"]

    # 会話記録 → 名刺
    saved_conversation = db_session.get(Conversation, conversation.id)
    assert saved_conversation is not None
    assert [c.name for c in saved_conversation.participants] == ["山田太郎"]


def test_one_card_can_have_many_conversations(db_session: Session, card: Card) -> None:
    """1 枚の名刺に複数の会話記録を持てること（1 対多）。

    同じ相手に何度も会うので、これが成り立たないと要件を満たせない。
    """
    base = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    for i in range(3):
        conversation = _conversation(card, met_at=base + timedelta(days=i))
        db_session.add(conversation)
        db_session.flush()
        _link(db_session, conversation, card)
    db_session.expire_all()

    saved_card = db_session.get(Card, card.id)
    assert saved_card is not None
    assert len(saved_card.conversations) == 3


def test_conversations_are_ordered_newest_first(db_session: Session, card: Card) -> None:
    """Card.conversations が新しい順（met_at の降順）に並ぶこと。

    order_by を指定しないと並び順が DB の都合になり、実行ごとに変わりうる
    （Issue #7 の「created_at だけでは並びが確定しない」と同じ話）。
    """
    base = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    for i, name in enumerate(["1 回目", "2 回目", "3 回目"]):
        conversation = _conversation(card, met_at=base + timedelta(days=i), event_name=name)
        db_session.add(conversation)
        db_session.flush()
        _link(db_session, conversation, card)
    db_session.expire_all()

    saved_card = db_session.get(Card, card.id)
    assert saved_card is not None
    assert [c.event_name for c in saved_card.conversations] == ["3 回目", "2 回目", "1 回目"]


def test_deleting_a_card_keeps_its_conversations(db_session: Session, card: Card) -> None:
    """名刺を削除しても会話記録は残り、参加関係だけが消えること（#67。PART-12）。

    #67 より前は、名刺の削除で会話記録も消えていた（CONV-05）。
    複数人の会話を扱えるようにしたので、「相手の名刺を消しても
    何を話したかは残す」形に変えた。
    """
    for day in (8, 9):
        conversation = _conversation(card, met_at=datetime(2026, 12, day, tzinfo=UTC))
        db_session.add(conversation)
        db_session.flush()
        _link(db_session, conversation, card)

    db_session.delete(card)
    db_session.flush()
    db_session.expire_all()

    # 会話記録は残り、参加関係だけが消える
    conversations = db_session.scalar(
        select(func.count()).select_from(Conversation).where(Conversation.owner_id == card.owner_id)
    )
    participations = db_session.scalar(
        select(func.count())
        .select_from(ConversationParticipant)
        .where(ConversationParticipant.card_id == card.id)
    )
    assert conversations == 2
    assert participations == 0


def test_cascade_works_at_the_database_level(db_session: Session, card: Card) -> None:
    """DB 側の ON DELETE CASCADE が、参加関係にだけ効いていること（PART-02）。

    なぜ生の SQL で消すのか:
        前のテストは ORM 経由の削除なので、SQLAlchemy 側の設定だけでも
        通ってしまう。ここでは ORM を通さずに DELETE を発行し、
        マイグレーションで付けた ON DELETE CASCADE が本当に効いているか
        （そして会話記録まで消していないか）を確かめる。

        これが無いと、ワーカーや psql から名刺を消したときに、
        外部キー制約違反で削除できない（または会話記録まで消える）ことに
        気づけない。
    """
    conversation = _conversation(card, met_at=datetime(2026, 12, 8, tzinfo=UTC))
    db_session.add(conversation)
    db_session.flush()
    _link(db_session, conversation, card)
    conversation_id = conversation.id
    db_session.expire_all()

    db_session.execute(text("DELETE FROM cards WHERE id = :card_id"), {"card_id": card.id})

    participations = db_session.scalar(
        select(func.count())
        .select_from(ConversationParticipant)
        .where(ConversationParticipant.card_id == card.id)
    )
    assert participations == 0
    assert db_session.get(Conversation, conversation_id) is not None


def test_deleting_a_card_keeps_other_cards_conversations(db_session: Session, card: Card) -> None:
    """削除が他の名刺の会話記録に影響しないこと。"""
    other_person = Person(owner_id=card.owner_id)
    db_session.add(other_person)
    db_session.flush()
    other_card = Card(name="佐藤花子", owner_id=card.owner_id, person_id=other_person.id)
    db_session.add(other_card)
    db_session.flush()

    mine = _conversation(card, met_at=datetime(2026, 12, 8, tzinfo=UTC))
    db_session.add(mine)
    db_session.flush()
    _link(db_session, mine, card)
    kept = _conversation(other_card, met_at=datetime(2026, 12, 8, tzinfo=UTC))
    db_session.add(kept)
    db_session.flush()
    _link(db_session, kept, other_card)

    db_session.delete(card)
    db_session.flush()
    db_session.expire_all()

    assert db_session.get(Conversation, kept.id) is not None
    assert [c.id for c in db_session.get(Card, other_card.id).conversations] == [kept.id]  # type: ignore[union-attr]


def test_conversation_requires_an_existing_owner(db_session: Session) -> None:
    """存在しないユーザーの id では保存できないこと（外部キー制約。PART-06）。

    アプリ側の確認を書き忘れても、DB が最後の砦として弾く。
    #67 より前は card_id への外部キーで同じことを確かめていた。
    """
    db_session.add(
        Conversation(owner_id=999_999, met_at=datetime(2026, 12, 8, tzinfo=UTC)),
    )

    with pytest.raises(IntegrityError):
        db_session.flush()

    # 失敗した flush のあとはセッションが使えないため、
    # このテストの中では巻き戻しておく（後片付けはフィクスチャが行う）
    db_session.rollback()


def test_conversation_requires_met_at(db_session: Session, card: Card) -> None:
    """met_at を省略すると保存できないこと（NOT NULL）。

    「いつ会ったか」は会話記録の軸になる値で、
    一覧の並び順（Issue #14）にも使うため必須にしている。
    """
    db_session.add(Conversation(owner_id=card.owner_id))

    with pytest.raises(IntegrityError):
        db_session.flush()

    db_session.rollback()
