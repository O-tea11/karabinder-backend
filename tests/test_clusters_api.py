"""課題のグループの取得 API のテスト（docs/specs/clusters-api.md §5）。

グループはジョブ（tests/test_clusters.py）を通さず、DB に直接入れる。
ここで確かめるのは「何を・どの順で・誰に返すか」だけ。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.embeddings import EMBEDDING_DIMENSIONS
from app.models.pain_point import PainPoint
from app.models.pain_point_cluster import PainPointCluster
from tests.auth_helpers import LoggedInUser, log_in_new_user


def _create_card(client: TestClient, name: str, **headers: Any) -> int:
    card = client.post("/cards", json={"name": name}, **headers)
    assert card.status_code == 201, card.text
    card_id: int = card.json()["id"]
    return card_id


def _create_conversation(client: TestClient, card_id: int, met_at: str, **headers: Any) -> int:
    created = client.post(f"/cards/{card_id}/conversations", json={"met_at": met_at}, **headers)
    assert created.status_code == 201, created.text
    conversation_id: int = created.json()["id"]
    return conversation_id


def _cluster(db: Session, owner_id: int, name: str) -> int:
    cluster = PainPointCluster(owner_id=owner_id, name=name)
    db.add(cluster)
    db.commit()
    return cluster.id


def _pain_point(
    db: Session, conversation_id: int, text: str, cluster_id: int | None, *, position: int = 0
) -> int:
    row = PainPoint(
        conversation_id=conversation_id,
        position=position,
        text=text,
        embedding=[0.1] * EMBEDDING_DIMENSIONS,
        cluster_id=cluster_id,
    )
    db.add(row)
    db.commit()
    return row.id


@contextmanager
def count_queries() -> Iterator[list[str]]:
    statements: list[str] = []

    def before_cursor_execute(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(Engine, "before_cursor_execute", before_cursor_execute)


class World:
    """自分のグループ 3 つ（在庫: 3 人、採用: 2 人、1 人だけ: 1 人）。"""

    def __init__(self, client: TestClient, db: Session, owner_id: int) -> None:
        self.stock = _cluster(db, owner_id, "在庫管理の手間")
        self.hiring = _cluster(db, owner_id, "採用難")
        self.lonely = _cluster(db, owner_id, "1 人だけ")

        self.yamada = _create_card(client, "山田")
        self.suzuki = _create_card(client, "鈴木")
        self.tanaka = _create_card(client, "田中")
        self.yamada_old = yamada_old = _create_conversation(
            client, self.yamada, "2026-11-01T10:00:00+09:00"
        )
        self.yamada_new = yamada_new = _create_conversation(
            client, self.yamada, "2026-12-10T10:00:00+09:00"
        )
        self.suzuki_conversation = suzuki = _create_conversation(
            client, self.suzuki, "2026-12-01T10:00:00+09:00"
        )
        self.tanaka_conversation = tanaka = _create_conversation(
            client, self.tanaka, "2026-12-05T10:00:00+09:00"
        )

        # 山田さんは在庫の課題を 2 回の会話で 2 件。在庫のグループの人数は 1 と数える
        self.yamada_old_stock = _pain_point(db, yamada_old, "在庫管理が手作業", self.stock)
        self.yamada_new_stock = _pain_point(db, yamada_new, "棚卸しが大変", self.stock)
        # 山田さんの採用の課題（同じ会話の 2 件目）
        self.yamada_hiring = _pain_point(db, yamada_new, "採用が進まない", self.hiring, position=1)
        self.yamada_other = _pain_point(db, yamada_new, "海外とのやり取り", None, position=2)
        self.suzuki_stock = _pain_point(db, suzuki, "在庫の数が合わない", self.stock)
        self.suzuki_hiring = _pain_point(db, suzuki, "応募が来ない", self.hiring, position=1)
        self.tanaka_stock = _pain_point(db, tanaka, "倉庫が狭い", self.stock)
        self.tanaka_lonely = _pain_point(db, tanaka, "一人の課題", self.lonely, position=1)


@pytest.fixture
def world(auth_client: TestClient, logged_in_user: LoggedInUser, db_session: Session) -> World:
    return World(auth_client, db_session, logged_in_user.id)


# ======================================================== GET /clusters


def test_list_returns_names_and_counts_in_order(auth_client: TestClient, world: World) -> None:
    """名前・人数・課題数を返し、人数の多い順に並べること（CAPI-04・CAPI-06、T-01・T-02）。"""
    response = auth_client.get("/clusters")

    assert response.status_code == 200, response.text
    assert response.json() == [
        {"id": world.stock, "name": "在庫管理の手間", "card_count": 3, "pain_point_count": 4},
        {"id": world.hiring, "name": "採用難", "card_count": 2, "pain_point_count": 2},
    ]


def test_list_breaks_ties_by_id(
    auth_client: TestClient, logged_in_user: LoggedInUser, db_session: Session, world: World
) -> None:
    """人数が同じなら id の小さい順（CAPI-06）。"""
    later = _cluster(db_session, logged_in_user.id, "あとから")
    for name in ("佐藤", "高橋"):
        conversation = _create_conversation(
            auth_client, _create_card(auth_client, name), "2026-12-01T10:00:00+09:00"
        )
        _pain_point(db_session, conversation, f"{name}の課題", later)

    ids = [cluster["id"] for cluster in auth_client.get("/clusters").json()]

    assert ids == [world.stock, world.hiring, later]


def test_list_hides_groups_with_one_card(auth_client: TestClient, world: World) -> None:
    """名刺が 1 枚以下のグループは一覧に出さないこと（CAPI-05、T-03）。"""
    ids = [cluster["id"] for cluster in auth_client.get("/clusters").json()]

    assert world.lonely not in ids


def test_list_excludes_other_users(
    client: TestClient, auth_client: TestClient, db_session: Session, world: World
) -> None:
    """他のユーザーのグループは一覧に出さないこと（CAPI-01、T-04）。"""
    other = log_in_new_user(client, "other@example.com")
    theirs = _cluster(db_session, other.id, "他人のグループ")
    for name in ("他人A", "他人B"):
        card_id = _create_card(client, name, headers=other.headers)
        conversation = _create_conversation(
            client, card_id, "2026-12-01T10:00:00+09:00", headers=other.headers
        )
        _pain_point(db_session, conversation, "他人の課題", theirs)

    mine = [cluster["id"] for cluster in auth_client.get("/clusters").json()]
    their_list = [c["id"] for c in client.get("/clusters", headers=other.headers).json()]

    assert theirs not in mine
    assert their_list == [theirs]


def test_list_empty(auth_client: TestClient) -> None:
    response = auth_client.get("/clusters")

    assert response.status_code == 200
    assert response.json() == []


# ======================================================== GET /clusters/{id}/cards


def test_cards_returns_members_and_their_pain_points(auth_client: TestClient, world: World) -> None:
    """名刺と、このグループに入っている課題だけを、決まった順で返すこと（CAPI-08・CAPI-09、T-05）。

    名刺は最後に会った日時の新しい順（山田 12/10 → 田中 12/05 → 鈴木 12/01）。
    課題は会話記録の新しい順（山田さんの 12/10 の課題 → 11/01 の課題）。
    山田さんの採用の課題・グループに入っていない課題は含めない。
    """
    response = auth_client.get(f"/clusters/{world.stock}/cards")

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["card"]["name"] for item in body] == ["山田", "田中", "鈴木"]
    assert [item["pain_points"] for item in body] == [
        [
            {
                "id": world.yamada_new_stock,
                "text": "棚卸しが大変",
                "conversation_id": world.yamada_new,
            },
            {
                "id": world.yamada_old_stock,
                "text": "在庫管理が手作業",
                "conversation_id": world.yamada_old,
            },
        ],
        [
            {
                "id": world.tanaka_stock,
                "text": "倉庫が狭い",
                "conversation_id": world.tanaka_conversation,
            }
        ],
        [
            {
                "id": world.suzuki_stock,
                "text": "在庫の数が合わない",
                "conversation_id": world.suzuki_conversation,
            }
        ],
    ]
    # 名刺は GET /cards の 1 件と同じ形（最後に会った日時・タグを含む）
    assert set(body[0]["card"]) == set(auth_client.get("/cards").json()[0])
    assert body[0]["card"]["last_met_at"].startswith("2026-12-10")


def test_cards_orders_pain_points_by_position_within_a_conversation(
    auth_client: TestClient, logged_in_user: LoggedInUser, db_session: Session
) -> None:
    """同じ会話記録の中では position の順（CAPI-09）。"""
    cluster = _cluster(db_session, logged_in_user.id, "グループ")
    conversation = _create_conversation(
        auth_client, _create_card(auth_client, "山田"), "2026-12-01T10:00:00+09:00"
    )
    _pain_point(db_session, conversation, "2 番目", cluster, position=1)
    _pain_point(db_session, conversation, "1 番目", cluster, position=0)

    body = auth_client.get(f"/clusters/{cluster}/cards").json()

    assert [p["text"] for p in body[0]["pain_points"]] == ["1 番目", "2 番目"]


def test_cards_returns_404_for_other_users_and_missing(
    client: TestClient, auth_client: TestClient, db_session: Session, world: World
) -> None:
    """他のユーザーのグループ・存在しない ID は同じ 404 にすること（CAPI-02、T-06）。"""
    other = log_in_new_user(client, "other@example.com")

    theirs = client.get(f"/clusters/{world.stock}/cards", headers=other.headers)
    missing = auth_client.get("/clusters/999999/cards")

    assert theirs.status_code == missing.status_code == 404
    assert theirs.json() == missing.json() == {"detail": "グループが見つかりません"}


def test_deleting_a_card_shrinks_the_group_at_once(auth_client: TestClient, world: World) -> None:
    """名刺を消すと、作り直しを待たずに減ること（CAPI-03・CAPI-10、T-07）。

    採用のグループは 2 人 → 1 人になり、一覧からは消えるが、
    ID を直接開けば残りの 1 人を返す（自分のグループなので 404 にしない）。
    """
    # keep_unassigned=true を付ける理由（#67。PART-31）:
    #   鈴木さんの会話は参加者がこの名刺だけなので、確認なしの削除は 409 で止まる。
    #   会話（と課題）は未割当として残り、グループからは名刺が減る
    assert auth_client.delete(f"/cards/{world.suzuki}?keep_unassigned=true").status_code == 204

    listing = {c["id"]: c for c in auth_client.get("/clusters").json()}
    assert listing[world.stock]["card_count"] == 2
    assert world.hiring not in listing

    response = auth_client.get(f"/clusters/{world.hiring}/cards")
    assert response.status_code == 200
    assert [item["card"]["name"] for item in response.json()] == ["山田"]


def test_cards_of_an_emptied_group(
    auth_client: TestClient, logged_in_user: LoggedInUser, db_session: Session
) -> None:
    """名刺が 0 枚になった自分のグループは、空の配列を返すこと（CAPI-10）。"""
    cluster = _cluster(db_session, logged_in_user.id, "空になった")

    response = auth_client.get(f"/clusters/{cluster}/cards")

    assert response.status_code == 200
    assert response.json() == []


# ======================================================== 共通


@pytest.mark.parametrize("path", ["/clusters", "/clusters/1/cards"])
def test_requires_login(client: TestClient, path: str) -> None:
    """ログインしていなければ 401（CAPI-01、T-08）。"""
    assert client.get(path).status_code == 401


def test_query_count_does_not_grow(
    auth_client: TestClient, logged_in_user: LoggedInUser, db_session: Session, world: World
) -> None:
    """問い合わせの回数が、グループ・名刺の数によらないこと（CAPI-07・CAPI-12、T-09）。"""
    with count_queries() as small_list:
        auth_client.get("/clusters")
    with count_queries() as small_cards:
        auth_client.get(f"/clusters/{world.stock}/cards")

    for index in range(5):
        extra = _cluster(db_session, logged_in_user.id, f"追加{index}")
        for name in ("甲", "乙", "丙"):
            card_id = _create_card(auth_client, f"{name}{index}")
            auth_client.post(f"/cards/{card_id}/tags", json={"name": f"タグ{index}"})
            conversation = _create_conversation(auth_client, card_id, "2026-12-01T10:00:00+09:00")
            _pain_point(db_session, conversation, "課題", extra)
            _pain_point(db_session, conversation, "課題", world.stock, position=1)

    with count_queries() as large_list:
        auth_client.get("/clusters")
    with count_queries() as large_cards:
        auth_client.get(f"/clusters/{world.stock}/cards")

    assert len(large_list) == len(small_list)
    assert len(large_cards) == len(small_cards)


def test_responses_contain_no_vectors(auth_client: TestClient, world: World) -> None:
    """レスポンスにベクトルを含めないこと（CAPI-11、T-10）。"""
    listing = auth_client.get("/clusters").text
    cards = auth_client.get(f"/clusters/{world.stock}/cards").text

    for text in (listing, cards):
        assert "embedding" not in text
        assert "0.1," not in text


def test_last_met_at_matches_card_list(auth_client: TestClient, world: World) -> None:
    """名刺の最後に会った日時は、GET /cards と同じ値であること（CAPI-08）。"""
    expected = {card["id"]: card["last_met_at"] for card in auth_client.get("/cards").json()}
    body = auth_client.get(f"/clusters/{world.stock}/cards").json()

    for item in body:
        assert item["card"]["last_met_at"] == expected[item["card"]["id"]]
        datetime.fromisoformat(item["card"]["last_met_at"])
