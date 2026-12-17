"""名刺のタグのテスト。

仕様書 docs/specs/tags.md（TAG-01〜TAG-27、テスト T-01〜T-20）に対応する。
CSV のタグの列（T-21・T-22）は tests/test_cards_export.py にある。

Issue #28 の完了条件:
    - tags テーブルと、名刺とタグをつなぐ中間テーブル（多対多）。タグはユーザーごと
    - 名刺へのタグの追加・削除と、自分のタグの一覧の取得
    - GET /cards?tag= でタグで絞り込める
    - 名刺の詳細と一覧のレスポンスにタグが含まれる

登場するユーザー:
    logged_in_user … 「自分」。auth_client はこのユーザーとしてリクエストを送る
    other          … 「他のユーザー」。headers=other.headers を付けてリクエストを送る
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.models.tag import CardTag, Tag
from app.models.user import User
from tests.auth_helpers import LoggedInUser, log_in_new_user


@pytest.fixture
def other(client: TestClient) -> LoggedInUser:
    return log_in_new_user(client, "other@example.com")


def _create_card(client: TestClient, name: str, headers: dict[str, str] | None = None) -> int:
    response = client.post("/cards", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    card_id: int = response.json()["id"]
    return card_id


def _attach(client: TestClient, card_id: int, name: str, expected: int = 201) -> dict[str, Any]:
    response = client.post(f"/cards/{card_id}/tags", json={"name": name})
    assert response.status_code == expected, response.text
    body: dict[str, Any] = response.json()
    return body


def _card_tags(client: TestClient, card_id: int) -> list[str]:
    response = client.get(f"/cards/{card_id}")
    assert response.status_code == 200, response.text
    return [tag["name"] for tag in response.json()["tags"]]


def _my_tags(client: TestClient) -> list[str]:
    response = client.get("/tags")
    assert response.status_code == 200, response.text
    return [tag["name"] for tag in response.json()]


def _listed_ids(client: TestClient, **params: str) -> list[int]:
    response = client.get("/cards", params=params)
    assert response.status_code == 200, response.text
    return [card["id"] for card in response.json()]


@contextmanager
def count_selects() -> Iterator[list[str]]:
    """この中で実行された SELECT 文を集める（tests/test_card_detail.py と同じ仕組み）。"""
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


# ================================================================ 付ける（T-01〜T-07）


def test_attach_tag(auth_client: TestClient) -> None:
    """T-01: タグを付けると 201 で TagRead が返り、詳細と一覧に出ること。

    TAG-13, TAG-14, TAG-22
    """
    card_id = _create_card(auth_client, "山田太郎")

    body = _attach(auth_client, card_id, "展示会A")

    assert set(body) == {"id", "name"}
    assert body["name"] == "展示会A"
    assert _card_tags(auth_client, card_id) == ["展示会A"]
    [listed] = auth_client.get("/cards").json()
    # 名刺に付いたタグには source が付く（#29、ATG-21）。
    # 付けたのは API からなので manual。POST /cards/{id}/tags が返す形（TagRead）には
    # source を含めない（ATG-22）ので、body と項目が 1 つ違う
    assert listed["tags"] == [{**body, "source": "manual"}]


def test_attach_same_tag_twice(auth_client: TestClient, db_session: Session) -> None:
    """T-02: 同じタグをもう一度付けると 200 で、タグも付与も増えないこと。

    TAG-02, TAG-04, TAG-14
    """
    card_id = _create_card(auth_client, "山田太郎")
    first = _attach(auth_client, card_id, "展示会A")

    second = _attach(auth_client, card_id, "展示会A", expected=200)

    assert second == first
    assert _card_tags(auth_client, card_id) == ["展示会A"]
    assert db_session.scalar(select(func.count()).select_from(Tag)) == 1
    assert db_session.scalar(select(func.count()).select_from(CardTag)) == 1


def test_same_name_on_another_card_reuses_tag(auth_client: TestClient) -> None:
    """T-03: 別の名刺に同じ名前で付けると、同じタグ（同じ id）が使われること（TAG-02, TAG-13）。"""
    yamada = _create_card(auth_client, "山田太郎")
    sato = _create_card(auth_client, "佐藤花子")

    first = _attach(auth_client, yamada, "展示会A")
    second = _attach(auth_client, sato, "展示会A")

    assert second["id"] == first["id"]
    assert _my_tags(auth_client) == ["展示会A"]


def test_tag_name_is_normalized(auth_client: TestClient) -> None:
    """T-04: 前後の空白を取り除き、NFKC で正規化すること（TAG-07）。

    全角の「ＶＩＰ」と半角の「VIP」は同じタグになる。別のタグになると、
    絞り込んだときに半分の名刺しか出てこない。
    """
    card_id = _create_card(auth_client, "山田太郎")

    first = _attach(auth_client, card_id, "  ＶＩＰ  ")
    second = _attach(auth_client, card_id, "VIP", expected=200)
    kana = _attach(auth_client, card_id, "ﾃﾝｼﾞｶｲ")

    assert first["name"] == "VIP"
    assert second["id"] == first["id"]
    assert kana["name"] == "テンジカイ"


@pytest.mark.parametrize("name", ["", "   ", "　", "あ" * 51])
def test_attach_rejects_invalid_name(auth_client: TestClient, name: str) -> None:
    """T-05: 空・空白だけ・51 文字以上は 422 になること（TAG-08）。全角の空白だけも空とみなす。"""
    card_id = _create_card(auth_client, "山田太郎")

    response = auth_client.post(f"/cards/{card_id}/tags", json={"name": name})

    assert response.status_code == 422


def test_attach_accepts_50_characters(auth_client: TestClient) -> None:
    """T-05: ちょうど 50 文字は通ること（TAG-08）。"""
    card_id = _create_card(auth_client, "山田太郎")

    body = _attach(auth_client, card_id, "あ" * 50)

    assert body["name"] == "あ" * 50


def test_attach_requires_name(auth_client: TestClient) -> None:
    """T-05: name が無ければ 422 になること（TAG-08）。"""
    card_id = _create_card(auth_client, "山田太郎")

    response = auth_client.post(f"/cards/{card_id}/tags", json={})

    assert response.status_code == 422


def test_tag_name_is_case_sensitive(auth_client: TestClient) -> None:
    """T-06: 英字の大文字と小文字は別のタグになること（TAG-09）。"""
    card_id = _create_card(auth_client, "山田太郎")

    upper = _attach(auth_client, card_id, "VIP")
    lower = _attach(auth_client, card_id, "vip")

    assert upper["id"] != lower["id"]
    assert _card_tags(auth_client, card_id) == ["VIP", "vip"]


def test_attach_existing_tag_inserted_directly(
    auth_client: TestClient, logged_in_user: LoggedInUser, db_session: Session
) -> None:
    """T-07: 先に DB にあるタグを付けても、一意制約の違反（500）にならないこと（TAG-15）。

    別のリクエストが「探してから作る」までの間にタグを作った状況を、
    DB に直接タグを入れて作る。探さずに INSERT だけすると、ここで 500 になる。
    """
    tag = Tag(owner_id=logged_in_user.id, name="展示会A")
    db_session.add(tag)
    db_session.flush()
    card_id = _create_card(auth_client, "山田太郎")

    body = _attach(auth_client, card_id, "展示会A")

    assert body["id"] == tag.id
    assert db_session.scalar(select(func.count()).select_from(Tag)) == 1


# ================================================================ 外す（T-08・T-09）


def test_detach_tag(auth_client: TestClient) -> None:
    """T-08: 外すと 204 で詳細から消え、GET /tags には残ること。2 回目は 404。

    TAG-17, TAG-19〜TAG-21
    """
    card_id = _create_card(auth_client, "山田太郎")
    tag = _attach(auth_client, card_id, "展示会A")
    _attach(auth_client, card_id, "見込み顧客")

    response = auth_client.delete(f"/cards/{card_id}/tags/{tag['id']}")

    assert response.status_code == 204
    assert response.content == b""
    assert _card_tags(auth_client, card_id) == ["見込み顧客"]
    # タグそのものは消さない（どの名刺にも付いていなくても残る）
    assert _my_tags(auth_client) == ["展示会A", "見込み顧客"]
    # 名刺も消えない
    assert auth_client.get(f"/cards/{card_id}").status_code == 200

    again = auth_client.delete(f"/cards/{card_id}/tags/{tag['id']}")
    assert again.status_code == 404


def test_detach_tag_not_on_card(auth_client: TestClient) -> None:
    """T-09: 付いていないタグ・存在しないタグを外すと、決まった本文の 404 になること（TAG-19）。"""
    yamada = _create_card(auth_client, "山田太郎")
    sato = _create_card(auth_client, "佐藤花子")
    tag = _attach(auth_client, sato, "展示会A")

    not_on_card = auth_client.delete(f"/cards/{yamada}/tags/{tag['id']}")
    missing = auth_client.delete(f"/cards/{yamada}/tags/999999")

    assert not_on_card.status_code == 404
    assert not_on_card.json() == {"detail": f"タグが見つかりません (id={tag['id']})"}
    assert missing.status_code == 404
    assert missing.json() == {"detail": "タグが見つかりません (id=999999)"}
    # 別の名刺に付いているタグはそのまま
    assert _card_tags(auth_client, sato) == ["展示会A"]


# ================================================================ 一覧と並び順（T-10・T-11）


def test_list_my_tags(auth_client: TestClient) -> None:
    """T-10: GET /tags が名前の順（文字コード順）に並び、付いていないタグも含むこと（TAG-10〜12）。

    大文字と小文字・英字と日本語が混ざる名前で確かめる。照合順序が en_US などだと、
    大文字と小文字をまとめて並べるので、この順番にならない。
    """
    assert _my_tags(auth_client) == []

    card_id = _create_card(auth_client, "山田太郎")
    for name in ["見込み顧客", "b-tag", "展示会A", "B-tag", "a-tag"]:
        _attach(auth_client, card_id, name)
    detached = auth_client.get("/tags").json()[0]
    auth_client.delete(f"/cards/{card_id}/tags/{detached['id']}")

    expected = sorted(["見込み顧客", "b-tag", "展示会A", "B-tag", "a-tag"])
    assert _my_tags(auth_client) == expected
    assert expected[0] == "B-tag"  # 文字コード順では大文字が先


def test_card_tags_are_sorted_and_present(auth_client: TestClient) -> None:
    """T-11: 名刺のタグが名前の順に並び、0 件でも空の配列が入ること（TAG-10, TAG-22）。"""
    tagged = _create_card(auth_client, "山田太郎")
    untagged = _create_card(auth_client, "佐藤花子")
    for name in ["見込み顧客", "b-tag", "B-tag"]:
        _attach(auth_client, tagged, name)

    assert _card_tags(auth_client, tagged) == sorted(["見込み顧客", "b-tag", "B-tag"])
    assert _card_tags(auth_client, untagged) == []
    by_id = {card["id"]: card for card in auth_client.get("/cards").json()}
    assert [tag["name"] for tag in by_id[tagged]["tags"]] == sorted(
        ["見込み顧客", "b-tag", "B-tag"]
    )
    assert by_id[untagged]["tags"] == []


def test_create_and_update_responses_include_tags(auth_client: TestClient) -> None:
    """T-11: 登録と編集の応答（CardRead）にも tags が入ること（TAG-22）。"""
    created = auth_client.post("/cards", json={"name": "山田太郎"})
    assert created.json()["tags"] == []
    card_id = created.json()["id"]
    _attach(auth_client, card_id, "展示会A")

    updated = auth_client.patch(f"/cards/{card_id}", json={"company": "株式会社サンプル"})

    assert [tag["name"] for tag in updated.json()["tags"]] == ["展示会A"]


# ================================================================ 持ち主（T-12・T-13）


def test_tags_are_per_user(
    client: TestClient, auth_client: TestClient, other: LoggedInUser
) -> None:
    """T-12: 自分のタグが他のユーザーに見えず、同じ名前でも別のタグになること。

    TAG-01, TAG-06, TAG-26
    """
    mine = _create_card(auth_client, "自分の名刺")
    my_tag = _attach(auth_client, mine, "展示会A")
    theirs = _create_card(client, "他人の名刺", headers=other.headers)

    their_tag = client.post(
        f"/cards/{theirs}/tags", json={"name": "展示会A"}, headers=other.headers
    )

    assert their_tag.status_code == 201
    assert their_tag.json()["id"] != my_tag["id"]
    assert client.get("/tags", headers=other.headers).json() == [their_tag.json()]
    # 他のユーザーが同じ名前で絞り込んでも、自分の名刺は出ない
    filtered = client.get("/cards", params={"tag": "展示会A"}, headers=other.headers)
    assert [card["id"] for card in filtered.json()] == [theirs]


def test_cannot_tag_other_users_card(
    client: TestClient, auth_client: TestClient, other: LoggedInUser
) -> None:
    """T-13: 他のユーザーの名刺へのタグ付け・取り外しが 404 になること（TAG-16, TAG-18）。"""
    theirs = _create_card(client, "他人の名刺", headers=other.headers)
    their_tag = client.post(
        f"/cards/{theirs}/tags", json={"name": "展示会A"}, headers=other.headers
    ).json()

    attach = auth_client.post(f"/cards/{theirs}/tags", json={"name": "見込み顧客"})
    detach = auth_client.delete(f"/cards/{theirs}/tags/{their_tag['id']}")

    assert attach.status_code == 404
    assert attach.json() == {"detail": f"名刺が見つかりません (id={theirs})"}
    assert detach.status_code == 404
    assert detach.json() == {"detail": f"名刺が見つかりません (id={theirs})"}
    their_card = client.get(f"/cards/{theirs}", headers=other.headers).json()
    assert [tag["name"] for tag in their_card["tags"]] == ["展示会A"]


def test_cannot_detach_other_users_tag_from_my_card(
    client: TestClient, auth_client: TestClient, other: LoggedInUser
) -> None:
    """T-13: 自分の名刺から、他のユーザーのタグの ID を外そうとすると 404 になること（TAG-19）。"""
    mine = _create_card(auth_client, "自分の名刺")
    theirs = _create_card(client, "他人の名刺", headers=other.headers)
    their_tag = client.post(
        f"/cards/{theirs}/tags", json={"name": "展示会A"}, headers=other.headers
    ).json()

    response = auth_client.delete(f"/cards/{mine}/tags/{their_tag['id']}")

    assert response.status_code == 404
    assert response.json() == {"detail": f"タグが見つかりません (id={their_tag['id']})"}


# ================================================================ 絞り込み（T-14〜T-16）


def test_filter_cards_by_tag(auth_client: TestClient) -> None:
    """T-14: ?tag= でそのタグの名刺だけが返り、正規化して完全一致で比べること（TAG-24）。"""
    yamada = _create_card(auth_client, "山田太郎")
    sato = _create_card(auth_client, "佐藤花子")
    _create_card(auth_client, "タグなし")
    _attach(auth_client, yamada, "展示会A")
    _attach(auth_client, yamada, "見込み顧客")
    _attach(auth_client, sato, "展示会AB")

    assert _listed_ids(auth_client, tag="展示会A") == [yamada]
    # 全角で書いても、正規化すると同じ名前
    assert _listed_ids(auth_client, tag=" 展示会Ａ ") == [yamada]
    # 部分一致はしない
    assert _listed_ids(auth_client, tag="展示会") == []
    assert sorted(_listed_ids(auth_client, tag="展示会AB")) == [sato]


def test_filter_by_tag_and_query(auth_client: TestClient) -> None:
    """T-15: q と tag の両方に当てはまる名刺だけが返ること（TAG-25）。"""
    yamada = _create_card(auth_client, "山田太郎")
    yamashita = _create_card(auth_client, "山下次郎")
    sato = _create_card(auth_client, "佐藤花子")
    for card_id in [yamada, sato]:
        _attach(auth_client, card_id, "展示会A")
    _attach(auth_client, yamashita, "見込み顧客")

    assert _listed_ids(auth_client, q="山", tag="展示会A") == [yamada]


def test_filter_by_unknown_or_empty_tag(auth_client: TestClient) -> None:
    """T-16: 無いタグは空の配列。空・空白だけなら絞り込まない。51 文字は 422（TAG-26, TAG-27）。"""
    tagged = _create_card(auth_client, "山田太郎")
    untagged = _create_card(auth_client, "佐藤花子")
    _attach(auth_client, tagged, "展示会A")

    assert _listed_ids(auth_client, tag="無いタグ") == []
    assert sorted(_listed_ids(auth_client, tag="")) == sorted([tagged, untagged])
    assert sorted(_listed_ids(auth_client, tag="   ")) == sorted([tagged, untagged])
    assert auth_client.get("/cards", params={"tag": "あ" * 51}).status_code == 422


# ================================================================ 削除の連鎖（T-17）


def test_deleting_card_keeps_tag(auth_client: TestClient, db_session: Session) -> None:
    """T-17: 名刺を削除すると付与は消え、タグは残ること（TAG-05）。"""
    card_id = _create_card(auth_client, "山田太郎")
    _attach(auth_client, card_id, "展示会A")

    assert auth_client.delete(f"/cards/{card_id}").status_code == 204

    assert _my_tags(auth_client) == ["展示会A"]
    assert db_session.scalar(select(func.count()).select_from(CardTag)) == 0


def test_deleting_user_deletes_tags(
    auth_client: TestClient, logged_in_user: LoggedInUser, db_session: Session
) -> None:
    """T-17: ユーザーを削除すると、そのユーザーのタグも消えること（TAG-03）。

    アカウント削除の API はまだ無いので、SQL で直接ユーザーを消す
    （tests/test_cards_owner.py と同じ。DB の ON DELETE CASCADE を確かめる）。
    """
    card_id = _create_card(auth_client, "山田太郎")
    _attach(auth_client, card_id, "展示会A")

    db_session.execute(delete(User).where(User.id == logged_in_user.id))
    db_session.flush()
    db_session.expire_all()

    assert db_session.scalar(select(func.count()).select_from(Tag)) == 0
    assert db_session.scalar(select(func.count()).select_from(CardTag)) == 0


# ================================================================ 性能（T-18）


def _tag_selects(client: TestClient) -> list[str]:
    with count_selects() as statements:
        response = client.get("/cards")
    assert response.status_code == 200, response.text
    return [statement for statement in statements if "tags" in statement]


def test_card_list_loads_tags_in_one_select(auth_client: TestClient) -> None:
    """T-18: 一覧で名刺が 1 枚でも 5 枚でも、タグの SELECT が 1 本であること（TAG-23）。

    名刺ごとに card.tags を読むと、枚数ぶん SELECT が増える（N+1）。
    """
    first = _create_card(auth_client, "1 枚目")
    _attach(auth_client, first, "展示会A")
    one = _tag_selects(auth_client)

    for i in range(4):
        card_id = _create_card(auth_client, f"{i + 2} 枚目")
        _attach(auth_client, card_id, f"タグ{i}")
    five = _tag_selects(auth_client)

    assert len(one) == len(five) == 1


# ================================================================ ログインと OpenAPI（T-19・T-20）


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/tags"),
        ("POST", "/cards/1/tags"),
        ("DELETE", "/cards/1/tags/1"),
    ],
)
def test_tag_endpoints_require_login(client: TestClient, method: str, path: str) -> None:
    """T-19: 3 本とも未ログインでは 401 になること（§3）。"""
    response = client.request(method, path, json={"name": "展示会A"})

    assert response.status_code == 401


def test_tags_in_openapi(auth_client: TestClient) -> None:
    """T-20: 3 本が OpenAPI に載り、CardRead と CardDetailRead の tags が必須であること（TAG-22）。

    必須でないと、フロントの型生成で tags?: になり、毎回 undefined の分岐を書くことになる。
    """
    schema = auth_client.get("/openapi.json").json()

    assert "get" in schema["paths"]["/tags"]
    assert "post" in schema["paths"]["/cards/{card_id}/tags"]
    assert "delete" in schema["paths"]["/cards/{card_id}/tags/{tag_id}"]
    components = schema["components"]["schemas"]
    for name in ["CardRead", "CardDetailRead"]:
        assert "tags" in components[name]["required"]
    assert set(components["TagRead"]["properties"]) == {"id", "name"}
    tag_param = {p["name"]: p for p in schema["paths"]["/cards"]["get"]["parameters"]}["tag"]
    assert tag_param["required"] is False


# ================================================================ 名前の変更（T-23〜T-27）


def _rename(client: TestClient, tag_id: int, name: str) -> Any:
    return client.patch(f"/tags/{tag_id}", json={"name": name})


def test_rename_tag(auth_client: TestClient) -> None:
    """T-23: 名前を変えると 200 で id はそのまま、付いていた名刺すべてで新しい名前になること。

    TAG-32, TAG-34。古い名前では絞り込めなくなる。
    """
    yamada = _create_card(auth_client, "山田太郎")
    sato = _create_card(auth_client, "佐藤花子")
    tag = _attach(auth_client, yamada, "展示会A")
    _attach(auth_client, sato, "展示会A")

    response = _rename(auth_client, tag["id"], "2026 秋 展示会A")

    assert response.status_code == 200
    assert response.json() == {"id": tag["id"], "name": "2026 秋 展示会A"}
    assert _card_tags(auth_client, yamada) == ["2026 秋 展示会A"]
    assert _card_tags(auth_client, sato) == ["2026 秋 展示会A"]
    assert sorted(_listed_ids(auth_client, tag="2026 秋 展示会A")) == sorted([yamada, sato])
    assert _listed_ids(auth_client, tag="展示会A") == []
    assert _my_tags(auth_client) == ["2026 秋 展示会A"]


@pytest.mark.parametrize("name", ["", "   ", "　", "あ" * 51])
def test_rename_rejects_invalid_name(auth_client: TestClient, name: str) -> None:
    """T-24: 名前の変更でも、空・空白だけ・51 文字以上は 422 になること（TAG-33）。"""
    card_id = _create_card(auth_client, "山田太郎")
    tag = _attach(auth_client, card_id, "展示会A")

    response = _rename(auth_client, tag["id"], name)

    assert response.status_code == 422
    assert _my_tags(auth_client) == ["展示会A"]


def test_rename_normalizes_and_requires_name(auth_client: TestClient) -> None:
    """T-24: 名前の変更でも正規化され、name が無ければ 422 になること（TAG-33）。"""
    card_id = _create_card(auth_client, "山田太郎")
    tag = _attach(auth_client, card_id, "展示会A")

    normalized = _rename(auth_client, tag["id"], "  ＶＩＰ  ")
    missing = auth_client.patch(f"/tags/{tag['id']}", json={})

    assert normalized.json()["name"] == "VIP"
    assert missing.status_code == 422


@pytest.mark.parametrize("new_name", ["見込み顧客", " 見込み顧客 "])
def test_rename_to_existing_name_conflicts(auth_client: TestClient, new_name: str) -> None:
    """T-25: 自分の別のタグと同じ名前には 409 で、名前も付与も変わらないこと（TAG-35）。

    2 つのタグをまとめると、利用者の気付かないうちに合わさって取り消せないので、断る。
    """
    card_id = _create_card(auth_client, "山田太郎")
    exhibition = _attach(auth_client, card_id, "展示会A")
    _attach(auth_client, card_id, "見込み顧客")

    response = _rename(auth_client, exhibition["id"], new_name)

    assert response.status_code == 409
    assert response.json() == {"detail": "同じ名前のタグがすでにあります"}
    assert _card_tags(auth_client, card_id) == ["展示会A", "見込み顧客"]
    assert _my_tags(auth_client) == ["展示会A", "見込み顧客"]


def test_rename_to_same_name_is_ok(auth_client: TestClient) -> None:
    """T-26: 今と同じ名前（正規化すると同じ）への変更は 200 になること（TAG-36）。

    自分自身と同じ名前を「すでにある名前」として 409 にしない。
    """
    card_id = _create_card(auth_client, "山田太郎")
    tag = _attach(auth_client, card_id, "VIP")

    response = _rename(auth_client, tag["id"], "ＶＩＰ")

    assert response.status_code == 200
    assert response.json() == tag


def test_rename_conflict_from_db_is_409(
    auth_client: TestClient, logged_in_user: LoggedInUser, db_session: Session
) -> None:
    """T-27: 一意制約の違反が起きても、500 ではなく 409 になること（TAG-37）。

    API を通さずに同じ名前のタグを DB に入れておく。409 が「アプリが先に確かめた結果」
    ではなく、DB の一意制約の違反を捕まえた結果でも返ることを確かめる。
    違反を捕まえずに commit だけする実装では、ここで 500 になる。
    """
    card_id = _create_card(auth_client, "山田太郎")
    tag = _attach(auth_client, card_id, "展示会A")
    db_session.add(Tag(owner_id=logged_in_user.id, name="見込み顧客"))
    db_session.commit()

    response = _rename(auth_client, tag["id"], "見込み顧客")

    assert response.status_code == 409
    assert _card_tags(auth_client, card_id) == ["展示会A"]


# ================================================================ 削除（T-28）


def test_delete_tag(auth_client: TestClient) -> None:
    """T-28: タグを削除すると 204 で、付いていた名刺から外れ、名刺は残ること（TAG-39〜TAG-41）。"""
    yamada = _create_card(auth_client, "山田太郎")
    sato = _create_card(auth_client, "佐藤花子")
    tag = _attach(auth_client, yamada, "展示会A")
    _attach(auth_client, sato, "展示会A")
    _attach(auth_client, yamada, "見込み顧客")

    response = auth_client.delete(f"/tags/{tag['id']}")

    assert response.status_code == 204
    assert response.content == b""
    assert _card_tags(auth_client, yamada) == ["見込み顧客"]
    assert _card_tags(auth_client, sato) == []
    assert _my_tags(auth_client) == ["見込み顧客"]
    assert _listed_ids(auth_client, tag="展示会A") == []

    again = auth_client.delete(f"/tags/{tag['id']}")
    assert again.status_code == 404
    assert again.json() == {"detail": f"タグが見つかりません (id={tag['id']})"}


# ================================================================ 持ち主・ログイン（T-29・T-30）


def test_cannot_rename_or_delete_other_users_tag(
    client: TestClient, auth_client: TestClient, other: LoggedInUser
) -> None:
    """T-29: 他のユーザーのタグ・存在しないタグの変更と削除は 404 で、内容は変わらないこと。

    TAG-38, TAG-41
    """
    theirs = _create_card(client, "他人の名刺", headers=other.headers)
    their_tag = client.post(
        f"/cards/{theirs}/tags", json={"name": "展示会A"}, headers=other.headers
    ).json()
    not_found = {"detail": f"タグが見つかりません (id={their_tag['id']})"}

    renamed = _rename(auth_client, their_tag["id"], "乗っ取り")
    deleted = auth_client.delete(f"/tags/{their_tag['id']}")
    missing_rename = _rename(auth_client, 999999, "名前")
    missing_delete = auth_client.delete("/tags/999999")

    assert (renamed.status_code, renamed.json()) == (404, not_found)
    assert (deleted.status_code, deleted.json()) == (404, not_found)
    assert missing_rename.status_code == 404
    assert missing_delete.status_code == 404
    assert client.get("/tags", headers=other.headers).json() == [their_tag]


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
def test_rename_and_delete_require_login(client: TestClient, method: str) -> None:
    """T-30: 変更と削除も、未ログインでは 401 になること（§3）。"""
    response = client.request(method, "/tags/1", json={"name": "展示会A"})

    assert response.status_code == 401


def test_rename_and_delete_in_openapi(auth_client: TestClient) -> None:
    """T-30: 変更と削除が OpenAPI に載ること。"""
    schema = auth_client.get("/openapi.json").json()

    operations = schema["paths"]["/tags/{tag_id}"]
    assert {"patch", "delete"} <= set(operations)
    assert "409" in operations["patch"]["responses"]
