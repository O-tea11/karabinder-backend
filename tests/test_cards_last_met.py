"""名刺一覧の「最後に会った日」（last_met_at）とその並び順のテスト。

Issue #14 の完了条件と、仕様書 docs/specs/cards.md 第 12 章（CARD-60〜CARD-63）に対応する。
    - GET /cards の各名刺に last_met_at（会話記録の met_at の最大値。無ければ null）が含まれる
    - 既定の並び順は last_met_at の降順。会話記録の無い名刺は後ろに created_at の降順
    - 名刺の件数が増えても、発行される SQL の数が増えない
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import Engine


def _create_card(client: TestClient, name: str) -> int:
    response = client.post("/cards", json={"name": name})
    assert response.status_code == 201, response.text
    card_id: int = response.json()["id"]
    return card_id


def _add_conversation(client: TestClient, card_id: int, met_at: str) -> None:
    response = client.post(f"/cards/{card_id}/conversations", json={"met_at": met_at})
    assert response.status_code == 201, response.text


def _cards(client: TestClient, **params: Any) -> list[dict[str, Any]]:
    response = client.get("/cards", params=params)
    assert response.status_code == 200, response.text
    body: list[dict[str, Any]] = response.json()
    return body


@contextmanager
def count_selects() -> Iterator[list[str]]:
    """この中で実行された SELECT 文を数える（tests/test_card_detail.py と同じ仕組み）。"""
    statements: list[str] = []

    def before_cursor_execute(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(Engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(Engine, "before_cursor_execute", before_cursor_execute)


def test_last_met_at_is_null_without_conversations(auth_client: TestClient) -> None:
    """会話記録が無い名刺の last_met_at が null になること。

    項目そのものは必ず返す（省略しない）。
    """
    _create_card(auth_client, "山田太郎")

    body = _cards(auth_client)

    assert body[0]["last_met_at"] is None


def test_last_met_at_is_the_latest_met_at(auth_client: TestClient) -> None:
    """last_met_at が会話記録の met_at の最大値になること。

    登録した順ではなく、会った日時の最大値。
    過去の会話を後から入力しても、最後に会った日は変わらない。
    """
    card_id = _create_card(auth_client, "山田太郎")
    _add_conversation(auth_client, card_id, "2026-12-08T10:00:00+09:00")
    _add_conversation(auth_client, card_id, "2026-12-15T10:00:00+09:00")  # これが最大
    _add_conversation(auth_client, card_id, "2026-12-01T10:00:00+09:00")  # 後から入力した過去

    body = _cards(auth_client)

    assert datetime.fromisoformat(body[0]["last_met_at"]) == datetime.fromisoformat(
        "2026-12-15T10:00:00+09:00"
    )


def test_last_met_at_counts_only_that_card(auth_client: TestClient) -> None:
    """他の名刺の会話記録が last_met_at に混ざらないこと。"""
    yamada = _create_card(auth_client, "山田太郎")
    sato = _create_card(auth_client, "佐藤花子")
    _add_conversation(auth_client, yamada, "2026-12-01T10:00:00+09:00")
    _add_conversation(auth_client, sato, "2026-12-15T10:00:00+09:00")

    by_name = {card["name"]: card for card in _cards(auth_client)}

    assert datetime.fromisoformat(by_name["山田太郎"]["last_met_at"]) == datetime.fromisoformat(
        "2026-12-01T10:00:00+09:00"
    )
    assert datetime.fromisoformat(by_name["佐藤花子"]["last_met_at"]) == datetime.fromisoformat(
        "2026-12-15T10:00:00+09:00"
    )


def test_cards_are_ordered_by_last_met_at(auth_client: TestClient) -> None:
    """最後に会った日の降順に並ぶこと（Issue #14 の完了条件）。

    登録順（created_at）とは逆になるデータを作って確かめる。
    これが効いていないと、一覧が「登録した順」のままになる。
    """
    # 登録は 古い会話 → 新しい会話 の順。最後に会った日の順では逆になる
    old_meeting = _create_card(auth_client, "1 か月前に会った人")
    recent_meeting = _create_card(auth_client, "昨日会った人")
    _add_conversation(auth_client, old_meeting, "2026-11-10T10:00:00+09:00")
    _add_conversation(auth_client, recent_meeting, "2026-12-09T10:00:00+09:00")

    body = _cards(auth_client)

    assert [card["name"] for card in body] == ["昨日会った人", "1 か月前に会った人"]


def test_cards_without_conversations_come_last(auth_client: TestClient) -> None:
    """会話記録の無い名刺が後ろに並ぶこと。

    PostgreSQL は降順のとき NULL を先に置く（NULLS FIRST が既定）ため、
    nullslast() を指定しないと、会話記録が 1 件も無い名刺が先頭に並ぶ。
    「最後に会った日」の一覧として意味をなさなくなる。
    """
    _create_card(auth_client, "まだ会話記録が無い人")
    met = _create_card(auth_client, "会った人")
    _add_conversation(auth_client, met, "2026-11-01T10:00:00+09:00")  # 古い日付でも前に出る

    body = _cards(auth_client)

    assert [card["name"] for card in body] == ["会った人", "まだ会話記録が無い人"]


def test_cards_without_conversations_are_ordered_by_created_at(auth_client: TestClient) -> None:
    """会話記録の無い名刺どうしは、登録の新しい順に並ぶこと。"""
    _create_card(auth_client, "先に登録した人")
    _create_card(auth_client, "後に登録した人")

    body = _cards(auth_client)

    assert [card["name"] for card in body] == ["後に登録した人", "先に登録した人"]


def test_ordering_works_with_pagination(auth_client: TestClient) -> None:
    """並び順がページ分けと併用できること。

    並び順が安定していないと、ページをまたいで同じ名刺が出たり
    消えたりする（Issue #7 で扱った話）。
    """
    for day, name in ((5, "12/05"), (15, "12/15"), (10, "12/10")):
        card_id = _create_card(auth_client, name)
        _add_conversation(auth_client, card_id, f"2026-12-{day:02d}T10:00:00+09:00")
    _create_card(auth_client, "会話記録なし")

    first = _cards(auth_client, limit=2)
    second = _cards(auth_client, limit=2, offset=2)

    assert [c["name"] for c in first] == ["12/15", "12/10"]
    assert [c["name"] for c in second] == ["12/05", "会話記録なし"]
    # ページをまたいで重複しないこと
    ids = [c["id"] for c in first + second]
    assert len(ids) == len(set(ids)) == 4


def test_search_results_also_have_last_met_at_and_ordering(auth_client: TestClient) -> None:
    """検索（q）の結果にも last_met_at が入り、同じ並び順になること。"""
    old_card = _create_card(auth_client, "山田太郎")
    new_card = _create_card(auth_client, "山田花子")
    _create_card(auth_client, "佐藤一郎")  # 検索に引っかからない
    _add_conversation(auth_client, old_card, "2026-11-01T10:00:00+09:00")
    _add_conversation(auth_client, new_card, "2026-12-09T10:00:00+09:00")

    body = _cards(auth_client, q="山田")

    assert [card["name"] for card in body] == ["山田花子", "山田太郎"]
    assert all(card["last_met_at"] is not None for card in body)


def test_card_detail_also_has_last_met_at(auth_client: TestClient) -> None:
    """詳細（GET /cards/{id}）にも last_met_at が入ること。

    一覧と詳細で項目が違うと、フロントが同じ「名刺」の型を使えなくなる。
    """
    card_id = _create_card(auth_client, "山田太郎")
    _add_conversation(auth_client, card_id, "2026-12-08T10:00:00+09:00")
    _add_conversation(auth_client, card_id, "2026-12-15T10:00:00+09:00")

    body = auth_client.get(f"/cards/{card_id}").json()

    assert datetime.fromisoformat(body["last_met_at"]) == datetime.fromisoformat(
        "2026-12-15T10:00:00+09:00"
    )


def test_create_and_update_responses_have_last_met_at(auth_client: TestClient) -> None:
    """登録・編集の応答にも last_met_at が入ること。

    CardRead の項目なので、同じ形を返すすべてのエンドポイントで必要になる。
    登録直後は会話記録が無いので null、会話記録を足したあとの編集では値が入る。
    """
    created = auth_client.post("/cards", json={"name": "山田太郎"}).json()
    assert created["last_met_at"] is None

    _add_conversation(auth_client, created["id"], "2026-12-15T10:00:00+09:00")
    updated = auth_client.patch(f"/cards/{created['id']}", json={"company": "株式会社"}).json()

    assert datetime.fromisoformat(updated["last_met_at"]) == datetime.fromisoformat(
        "2026-12-15T10:00:00+09:00"
    )


def test_query_count_does_not_grow_with_the_number_of_cards(auth_client: TestClient) -> None:
    """名刺の件数が増えても、発行される SQL の数が増えないこと（Issue #14 の完了条件）。

    ここが本物の N+1 になりうる場所:
        名刺 1 件ごとに「最後に会った日」を Python 側で求める実装
        （card.conversations を読む、または 1 件ずつ集計する）にすると、
        名刺 10 件の一覧で問い合わせが 10 回増える。

        相関副問い合わせを 1 本の SELECT に埋め込んでいれば、
        名刺が 1 件でも 10 件でも SQL の数は変わらない。

    Issue #13 の同種のテストとの違い:
        あちらは「1 枚の名刺に対する会話記録の件数」を変えていたため、
        遅延読み込みでも数が変わらず、実装の違いを検出できなかった。
        こちらは「名刺の件数」を変えるので、件数ぶん増える実装なら必ず落ちる。
    """
    card_id = _create_card(auth_client, "1 件目")
    _add_conversation(auth_client, card_id, "2026-12-01T10:00:00+09:00")
    with count_selects() as few:
        assert len(_cards(auth_client)) == 1

    for i in range(2, 11):  # 合計 10 件にする
        card_id = _create_card(auth_client, f"{i} 件目")
        _add_conversation(auth_client, card_id, f"2026-12-{i:02d}T10:00:00+09:00")
    with count_selects() as many:
        assert len(_cards(auth_client)) == 10

    assert len(many) == len(few), (
        f"名刺の件数で SELECT の数が変わっている（1 件: {len(few)}、10 件: {len(many)}）。"
        "N+1 になっていないか確認する"
    )


def test_cards_list_openapi_includes_last_met_at(auth_client: TestClient) -> None:
    """OpenAPI 仕様に last_met_at が載り、必須の項目になっていること。

    null になりうる項目だが、項目そのものは必ず返す。
    required から外れると、生成される型が last_met_at?: string | null になり、
    フロントに「項目が無い場合」の分岐が生まれる。
    """
    schema = auth_client.get("/openapi.json").json()

    card_read = schema["components"]["schemas"]["CardRead"]
    assert "last_met_at" in card_read["properties"]
    assert "last_met_at" in card_read["required"]

    # 詳細の形にも（CardRead を継承しているため）含まれる
    assert "last_met_at" in schema["components"]["schemas"]["CardDetailRead"]["required"]
