"""会話記録（conversations テーブル）のモデルのテスト。

Issue #11 の完了条件と、仕様書 docs/specs/conversations.md の CONV-01〜CONV-08 を確認する。
    - Conversation モデルと conversations テーブルがある
    - Card.conversations と Conversation.card で互いにたどれる
    - 名刺を削除すると、その会話記録も消える（ON DELETE CASCADE）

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
    """会話記録を 1 件作る（まだ DB には入れない）。"""
    return Conversation(card_id=card.id, met_at=met_at, **fields)


def test_create_conversation_with_all_columns(db_session: Session, card: Card) -> None:
    """全項目を入れて保存し、読み直せること。"""
    met_at = datetime(2026, 12, 8, 10, 30, tzinfo=UTC)
    conversation = Conversation(
        card_id=card.id,
        met_at=met_at,
        event_name="◯◯展示会",
        audio_key="conversations/1/audio",
        transcript="本日はありがとうございました。……",
        summary="新しい在庫管理の仕組みを探している",
    )
    db_session.add(conversation)
    db_session.flush()

    # 識別マップ（キャッシュ）を捨てて、DB から読み直させる
    db_session.expire_all()
    saved = db_session.get(Conversation, conversation.id)

    assert saved is not None
    assert saved.card_id == card.id
    assert saved.met_at == met_at
    assert saved.event_name == "◯◯展示会"
    assert saved.audio_key == "conversations/1/audio"
    assert saved.transcript == "本日はありがとうございました。……"
    assert saved.summary == "新しい在庫管理の仕組みを探している"
    # created_at と updated_at は DB が入れる
    assert saved.created_at is not None
    assert saved.updated_at is not None


def test_create_conversation_with_only_required_columns(db_session: Session, card: Card) -> None:
    """card_id と met_at だけで保存できること（他の項目は任意）。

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
    """Card.conversations と Conversation.card で互いにたどれること。

    DB の外部キーだけでは、Python のオブジェクトは互いを知らない。
    relationship と back_populates を書くことで、
    片方を設定するともう片方からも見えるようになる。
    """
    conversation = _conversation(
        card, met_at=datetime(2026, 12, 8, 10, 30, tzinfo=UTC), event_name="◯◯展示会"
    )
    db_session.add(conversation)
    db_session.flush()
    db_session.expire_all()

    # 名刺 → 会話記録
    saved_card = db_session.get(Card, card.id)
    assert saved_card is not None
    assert [c.event_name for c in saved_card.conversations] == ["◯◯展示会"]

    # 会話記録 → 名刺
    saved_conversation = db_session.get(Conversation, conversation.id)
    assert saved_conversation is not None
    assert saved_conversation.card.name == "山田太郎"


def test_one_card_can_have_many_conversations(db_session: Session, card: Card) -> None:
    """1 枚の名刺に複数の会話記録を持てること（1 対多）。

    同じ相手に何度も会うので、これが成り立たないと要件を満たせない。
    """
    base = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    for i in range(3):
        db_session.add(_conversation(card, met_at=base + timedelta(days=i)))
    db_session.flush()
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
        db_session.add(_conversation(card, met_at=base + timedelta(days=i), event_name=name))
    db_session.flush()
    db_session.expire_all()

    saved_card = db_session.get(Card, card.id)
    assert saved_card is not None
    assert [c.event_name for c in saved_card.conversations] == ["3 回目", "2 回目", "1 回目"]


def test_deleting_a_card_deletes_its_conversations(db_session: Session, card: Card) -> None:
    """名刺を削除すると、その会話記録も消えること（Issue #11 の完了条件）。

    Issue #9 で先送りにした判断に答えるもの。
    相手の分からない会話記録が残らないようにする。
    """
    db_session.add(_conversation(card, met_at=datetime(2026, 12, 8, tzinfo=UTC)))
    db_session.add(_conversation(card, met_at=datetime(2026, 12, 9, tzinfo=UTC)))
    db_session.flush()

    db_session.delete(card)
    db_session.flush()

    # 行が残っていないことを DB に問い合わせて確認する
    db_session.expire_all()
    remaining = db_session.scalar(
        select(func.count()).select_from(Conversation).where(Conversation.card_id == card.id)
    )
    assert remaining == 0


def test_cascade_works_at_the_database_level(db_session: Session, card: Card) -> None:
    """DB 側の ON DELETE CASCADE が効いていること。

    なぜ生の SQL で消すのか:
        前のテストは ORM 経由の削除なので、SQLAlchemy 側の設定
        （cascade="all, delete-orphan"）だけでも通ってしまう。
        ここでは ORM を通さずに DELETE を発行し、
        マイグレーションで付けた ON DELETE CASCADE が
        本当に効いているかを確かめる。

        これが無いと、ワーカーや psql から名刺を消したときに、
        外部キー制約違反で削除できない（または孤児が残る）ことに
        気づけない。
    """
    db_session.add(_conversation(card, met_at=datetime(2026, 12, 8, tzinfo=UTC)))
    db_session.flush()
    db_session.expire_all()

    db_session.execute(text("DELETE FROM cards WHERE id = :card_id"), {"card_id": card.id})

    remaining = db_session.scalar(
        select(func.count()).select_from(Conversation).where(Conversation.card_id == card.id)
    )
    assert remaining == 0


def test_deleting_a_card_keeps_other_cards_conversations(db_session: Session, card: Card) -> None:
    """削除が他の名刺の会話記録に影響しないこと。"""
    other_person = Person(owner_id=card.owner_id)
    db_session.add(other_person)
    db_session.flush()
    other_card = Card(name="佐藤花子", owner_id=card.owner_id, person_id=other_person.id)
    db_session.add(other_card)
    db_session.flush()

    db_session.add(_conversation(card, met_at=datetime(2026, 12, 8, tzinfo=UTC)))
    kept = _conversation(other_card, met_at=datetime(2026, 12, 8, tzinfo=UTC))
    db_session.add(kept)
    db_session.flush()

    db_session.delete(card)
    db_session.flush()
    db_session.expire_all()

    assert db_session.get(Conversation, kept.id) is not None


def test_conversation_requires_an_existing_card(db_session: Session) -> None:
    """存在しない名刺の id では保存できないこと（外部キー制約）。

    アプリ側の確認を書き忘れても、DB が最後の砦として弾く。
    """
    db_session.add(
        Conversation(card_id=999_999, met_at=datetime(2026, 12, 8, tzinfo=UTC)),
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
    db_session.add(Conversation(card_id=card.id))

    with pytest.raises(IntegrityError):
        db_session.flush()

    db_session.rollback()
