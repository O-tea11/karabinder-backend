"""GET /cards の業界・タグ・会った期間の絞り込み（Issue #72）のテスト。

仕様書 docs/specs/card-filters.md §4 に対応する。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import Engine

from tests.auth_helpers import log_in_new_user


def _switch_to_new_user(client: TestClient, email: str) -> None:
    """新しいユーザーでログインし、以降の呼び出しをそのユーザーとして行う。"""
    client.headers.update(log_in_new_user(client, email).headers)


def _create_card(client: TestClient, name: str, **fields: Any) -> int:
    response = client.post("/cards", json={"name": name, **fields})
    assert response.status_code == 201, response.text
    card_id: int = response.json()["id"]
    return card_id


def _add_conversation(client: TestClient, card_id: int, met_at: str) -> int:
    response = client.post(f"/cards/{card_id}/conversations", json={"met_at": met_at})
    assert response.status_code == 201, response.text
    conversation_id: int = response.json()["id"]
    return conversation_id


def _tag_conversation(client: TestClient, conversation_id: int, name: str) -> None:
    response = client.post(f"/conversations/{conversation_id}/tags", json={"name": name})
    assert response.status_code in {200, 201}, response.text


def _tag_card(client: TestClient, card_id: int, name: str) -> None:
    response = client.post(f"/cards/{card_id}/tags", json={"name": name})
    assert response.status_code in {200, 201}, response.text


def _names(client: TestClient, **params: str | int) -> list[str]:
    response = client.get("/cards", params=params)
    assert response.status_code == 200, response.text
    return [card["name"] for card in response.json()]


# ================================================================ 業界


def test_industry_matches_exactly(auth_client: TestClient) -> None:
    """業界は完全一致。空白だけなら絞り込まない。101 文字は 422（FILT-04、T-01）。"""
    _create_card(auth_client, "製造の人", industry="製造")
    _create_card(auth_client, "製造業の人", industry="製造業")
    _create_card(auth_client, "業界なし")

    assert _names(auth_client, industry="製造") == ["製造の人"]
    assert _names(auth_client, industry=" 製造 ") == ["製造の人"], "前後の空白は除く"
    assert len(_names(auth_client, industry="   ")) == 3, "空白だけなら絞り込まない"
    assert auth_client.get("/cards", params={"industry": "あ" * 101}).status_code == 422


# ================================================================ 会った期間


def test_period_is_inclusive_and_uses_jst(auth_client: TestClient) -> None:
    """両端の日を含み、日本時間の日付で区切ること（FILT-05、T-02）。"""
    cases = {
        "前日の最後": "2026-12-09T23:59:00+09:00",
        "初日の最初": "2026-12-10T00:00:00+09:00",
        "最終日の最後": "2026-12-20T23:59:59+09:00",
        "翌日の最初": "2026-12-21T00:00:00+09:00",
        # UTC では 12/09 だが、日本時間では 12/10 の朝 8 時
        "UTC だと前日": "2026-12-09T23:00:00+00:00",
    }
    for name, met_at in cases.items():
        _add_conversation(auth_client, _create_card(auth_client, name), met_at)

    names = _names(auth_client, **{"from": "2026-12-10", "to": "2026-12-20"})

    assert sorted(names) == sorted(["初日の最初", "最終日の最後", "UTC だと前日"])


def test_period_with_only_from_or_to(auth_client: TestClient) -> None:
    """from だけ・to だけでも絞り込めること（FILT-06、T-03）。"""
    _add_conversation(auth_client, _create_card(auth_client, "11月"), "2026-11-15T10:00:00+09:00")
    _add_conversation(auth_client, _create_card(auth_client, "12月"), "2026-12-15T10:00:00+09:00")

    assert _names(auth_client, **{"from": "2026-12-01"}) == ["12月"]
    assert _names(auth_client, to="2026-11-30") == ["11月"]


def test_reversed_or_malformed_period_is_422(auth_client: TestClient) -> None:
    """from が to より後・日付の形が違うときは 422（FILT-08、T-04）。"""
    reversed_period = auth_client.get("/cards", params={"from": "2026-12-20", "to": "2026-12-10"})
    assert reversed_period.status_code == 422
    assert reversed_period.json() == {"detail": "from は to 以前の日付にしてください"}

    for value in ("2026/12/01", "12-01", "2026-13-01"):
        response = auth_client.get("/cards", params={"from": value})
        assert response.status_code == 422, value


def test_period_excludes_cards_without_conversations(auth_client: TestClient) -> None:
    """期間を指定すると、会話記録の無い名刺は返らないこと（FILT-07、T-05）。

    名刺の登録日（今日）は期間の中だが、登録日では代えない。
    """
    _create_card(auth_client, "会話なし")
    with_conversation = _create_card(auth_client, "会話あり")
    _add_conversation(auth_client, with_conversation, "2026-12-15T10:00:00+09:00")

    assert _names(auth_client, **{"from": "2026-01-01", "to": "2099-12-31"}) == ["会話あり"]
    assert sorted(_names(auth_client)) == ["会話あり", "会話なし"], "期間なしなら両方"


# ================================================================ タグ


def test_tag_matches_conversation_tags_and_card_tags(auth_client: TestClient) -> None:
    """会話のタグでも名刺のタグでも見つかること（FILT-10、T-06）。"""
    by_conversation = _create_card(auth_client, "会話のタグ")
    _tag_conversation(
        auth_client,
        _add_conversation(auth_client, by_conversation, "2026-12-15T10:00:00+09:00"),
        "在庫管理",
    )
    _tag_card(auth_client, _create_card(auth_client, "名刺のタグ"), "在庫管理")
    _create_card(auth_client, "タグなし")

    assert sorted(_names(auth_client, tag="在庫管理")) == ["会話のタグ", "名刺のタグ"]


def test_conversation_tag_outside_period_does_not_match(auth_client: TestClient) -> None:
    """期間の外の会話に付いたタグでは見つからないこと（FILT-11、T-07）。

    「11 月の会話で在庫の話をし、12 月にも会ったが別の話をした」相手は、
    12 月 × 在庫管理 では出ない。11 月を含めれば出る。
    """
    card_id = _create_card(auth_client, "山田")
    november = _add_conversation(auth_client, card_id, "2026-11-15T10:00:00+09:00")
    _tag_conversation(auth_client, november, "在庫管理")
    _add_conversation(auth_client, card_id, "2026-12-15T10:00:00+09:00")

    december = {"tag": "在庫管理", "from": "2026-12-01", "to": "2026-12-31"}
    assert _names(auth_client, **december) == []
    assert _names(auth_client, **{**december, "from": "2026-11-01"}) == ["山田"]


def test_card_tag_counts_regardless_of_period(auth_client: TestClient) -> None:
    """名刺のタグは期間によらず見る。期間の中に会話は必要（FILT-11、T-08）。"""
    met_in_december = _create_card(auth_client, "12月に会った")
    _tag_card(auth_client, met_in_december, "VIP")
    _add_conversation(auth_client, met_in_december, "2026-12-15T10:00:00+09:00")
    met_in_november = _create_card(auth_client, "11月に会った")
    _tag_card(auth_client, met_in_november, "VIP")
    _add_conversation(auth_client, met_in_november, "2026-11-15T10:00:00+09:00")

    assert _names(auth_client, tag="VIP", **{"from": "2026-12-01"}) == ["12月に会った"]


def test_conversation_tag_matches_every_participant(auth_client: TestClient) -> None:
    """1 つの会話に参加した名刺は、会話のタグでどれも見つかること（FILT-10、T-12）。"""
    first = _create_card(auth_client, "山田")
    second = _create_card(auth_client, "佐藤")
    _create_card(auth_client, "参加していない")
    conversation_id = _add_conversation(auth_client, first, "2026-12-15T10:00:00+09:00")
    updated = auth_client.put(
        f"/conversations/{conversation_id}/participants",
        json={"expected_card_ids": [first], "card_ids": [first, second]},
    )
    assert updated.status_code == 200, updated.text
    _tag_conversation(auth_client, conversation_id, "在庫管理")

    assert sorted(_names(auth_client, tag="在庫管理")) == ["佐藤", "山田"]


# ================================================================ 組み合わせ


def test_all_conditions_are_combined_with_and(auth_client: TestClient) -> None:
    """業界・タグ・期間・q をすべて満たす名刺だけが返ること（FILT-01、T-09）。"""

    def seed(name: str, industry: str, tag: str, met_at: str) -> None:
        card_id = _create_card(auth_client, name, industry=industry)
        _tag_conversation(auth_client, _add_conversation(auth_client, card_id, met_at), tag)

    seed("山田 正解", "製造", "在庫管理", "2026-12-15T10:00:00+09:00")
    seed("山田 業界違い", "小売", "在庫管理", "2026-12-15T10:00:00+09:00")
    seed("山田 タグ違い", "製造", "採用", "2026-12-15T10:00:00+09:00")
    seed("山田 期間違い", "製造", "在庫管理", "2026-11-15T10:00:00+09:00")
    seed("佐藤 名前違い", "製造", "在庫管理", "2026-12-15T10:00:00+09:00")

    params = {"q": "山田", "industry": "製造", "tag": "在庫管理", "from": "2026-12-01"}
    assert _names(auth_client, **params) == ["山田 正解"]


def test_other_users_cards_never_match(client: TestClient) -> None:
    """他のユーザーの名刺は、同じ条件でも返らないこと（FILT-03、T-10）。"""
    _switch_to_new_user(client, "other-filters@example.com")
    other_card = _create_card(client, "他人", industry="製造")
    conversation_id = _add_conversation(client, other_card, "2026-12-15T10:00:00+09:00")
    _tag_conversation(client, conversation_id, "在庫管理")

    _switch_to_new_user(client, "me-filters@example.com")
    _create_card(client, "自分（業界なし）")

    params = {"industry": "製造", "tag": "在庫管理", "from": "2026-12-01"}
    assert _names(client, **params) == []
    assert _names(client, industry="製造") == []
    assert _names(client, tag="在庫管理") == []


def test_last_met_at_and_order_ignore_the_period(auth_client: TestClient) -> None:
    """期間を指定しても last_met_at は全部の会話から求め、並びも一覧と同じ（FILT-09、T-11）。"""
    early = _create_card(auth_client, "12/10 と 12/25")
    _add_conversation(auth_client, early, "2026-12-10T10:00:00+09:00")
    _add_conversation(auth_client, early, "2026-12-25T10:00:00+09:00")
    late = _create_card(auth_client, "12/12")
    _add_conversation(auth_client, late, "2026-12-12T10:00:00+09:00")

    response = auth_client.get("/cards", params={"from": "2026-12-01", "to": "2026-12-15"})

    assert response.status_code == 200
    body = response.json()
    assert [card["name"] for card in body] == ["12/10 と 12/25", "12/12"]
    assert body[0]["last_met_at"].startswith("2026-12-25"), "期間の外の 12/25 が最後に会った日"


def test_filters_work_with_pagination(auth_client: TestClient) -> None:
    """絞り込みと limit・offset を一緒に使えること（FILT-02、T-13）。"""
    for day in range(10, 15):
        _create_card(auth_client, f"製造 12/{day}", industry="製造")
        _add_conversation(
            auth_client,
            _create_card(auth_client, f"製造 会った 12/{day}", industry="製造"),
            f"2026-12-{day}T10:00:00+09:00",
        )

    params: dict[str, str | int] = {"industry": "製造", "from": "2026-12-01"}
    first = _names(auth_client, **params, limit=2)
    second = _names(auth_client, **params, limit=2, offset=2)

    assert first == ["製造 会った 12/14", "製造 会った 12/13"]
    assert second == ["製造 会った 12/12", "製造 会った 12/11"]


@contextmanager
def _count_selects() -> Iterator[list[str]]:
    statements: list[str] = []

    def before_cursor_execute(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(Engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(Engine, "before_cursor_execute", before_cursor_execute)


def _seed_matching(client: TestClient, count: int) -> None:
    for index in range(count):
        card_id = _create_card(client, f"一致 {index}", industry="製造")
        # 名刺ごとに別のタグにする。同じタグだと、タグを 1 件ずつ読む作りに戻っても
        # 2 枚目以降は読み込み済みのタグが使われ、SELECT の本数の差に表れない
        _tag_card(client, card_id, f"VIP{index}")
        _tag_conversation(
            client, _add_conversation(client, card_id, "2026-12-15T10:00:00+09:00"), "在庫管理"
        )


def _filtered_selects(client: TestClient) -> int:
    params = {"q": "一致", "industry": "製造", "tag": "在庫管理", "from": "2026-12-01"}
    with _count_selects() as statements:
        response = client.get("/cards", params=params)
    assert response.status_code == 200
    return len(statements)


def test_select_count_does_not_grow_with_cards(client: TestClient) -> None:
    """名刺が 1 枚でも 5 枚でも、すべての条件を付けた SELECT の本数が同じ（FILT-12、T-14）。"""
    _switch_to_new_user(client, "one-filters@example.com")
    _seed_matching(client, 1)
    one = _filtered_selects(client)

    _switch_to_new_user(client, "five-filters@example.com")
    _seed_matching(client, 5)
    five = _filtered_selects(client)

    assert one == five


def test_openapi_lists_the_new_parameters(auth_client: TestClient) -> None:
    """/openapi.json に industry・from・to が載ること（FILT-01、T-15）。"""
    schema = auth_client.get("/openapi.json").json()
    parameters = {param["name"] for param in schema["paths"]["/cards"]["get"]["parameters"]}

    assert {"industry", "from", "to", "q", "tag"} <= parameters


def test_last_possible_to_date_means_no_upper_bound(auth_client: TestClient) -> None:
    """to=9999-12-31（date の最大）でも 500 にならず、上限なしと同じになること（FILT-05、T-16）。

    「翌日の 0:00 未満」に直すと 10000-01-01 になり、Python の date では表せない。
    """
    _add_conversation(auth_client, _create_card(auth_client, "会った"), "2026-12-15T10:00:00+09:00")

    assert _names(auth_client, to="9999-12-31") == ["会った"]
    assert _names(auth_client, **{"from": "9999-12-31", "to": "9999-12-31"}) == []
