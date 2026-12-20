"""会話ごとのタグ（Issue #71）のテスト。

仕様書 docs/specs/conversation-tags.md §5 の受け入れ条件に対応する。

名刺のタグ（tests/test_tags.py）と分けている理由:
    付ける相手が違うだけで操作は同じだが、「混ざらないこと」（CTAG-03）は
    両方を並べて確かめる必要がある。会話側の確認をこのファイルにまとめる。
"""

from fastapi.testclient import TestClient

from tests.auth_helpers import LoggedInUser, log_in_new_user

MET_AT = "2026-12-15T10:30:00+09:00"


def _create_conversation(client: TestClient, **extra: object) -> tuple[int, int]:
    """名刺と会話記録を作り、(名刺 ID, 会話記録 ID) を返す。"""
    card = client.post("/cards", json={"name": "山田太郎"})
    assert card.status_code == 201, card.text
    card_id: int = card.json()["id"]
    created = client.post(f"/cards/{card_id}/conversations", json={"met_at": MET_AT, **extra})
    assert created.status_code == 201, created.text
    return card_id, created.json()["id"]


def _attach(client: TestClient, conversation_id: int, name: str) -> dict[str, object]:
    response = client.post(f"/conversations/{conversation_id}/tags", json={"name": name})
    assert response.status_code in {200, 201}, response.text
    body: dict[str, object] = response.json()
    return body


def _conversation_tags(client: TestClient, conversation_id: int) -> list[str]:
    """会話の出力に入っているタグの名前を返す。"""
    response = client.get(f"/conversations/{conversation_id}")
    assert response.status_code == 200, response.text
    return [tag["name"] for tag in response.json()["tags"]]


# ================================================================ 付ける


def test_attach_returns_201_and_shows_in_the_conversation(auth_client: TestClient) -> None:
    """タグを付けると 201 で、会話の出力に入ること（CTAG-08、CTAG-15、T-01）。"""
    _card_id, conversation_id = _create_conversation(auth_client)

    response = auth_client.post(f"/conversations/{conversation_id}/tags", json={"name": "二重入力"})

    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == {"id", "name"}, "会話のタグに source は返さない（CTAG-07）"
    assert body["name"] == "二重入力"
    assert _conversation_tags(auth_client, conversation_id) == ["二重入力"]


def test_attach_twice_returns_200_and_does_not_duplicate(auth_client: TestClient) -> None:
    """もう付いているタグを付け直すと 200 で、増えないこと（CTAG-10、T-02）。

    二度押しされても結果が変わらないようにする（名刺のタグ TAG-14 と同じ）。
    """
    _card_id, conversation_id = _create_conversation(auth_client)
    first = _attach(auth_client, conversation_id, "二重入力")

    response = auth_client.post(f"/conversations/{conversation_id}/tags", json={"name": "二重入力"})

    assert response.status_code == 200, response.text
    assert response.json()["id"] == first["id"]
    assert _conversation_tags(auth_client, conversation_id) == ["二重入力"]


def test_attach_normalizes_the_name(auth_client: TestClient) -> None:
    """名前が正規化されること（TAG-07、CTAG-08、T-03）。"""
    _card_id, conversation_id = _create_conversation(auth_client)

    body = _attach(auth_client, conversation_id, "　ＶＩＰ　")

    assert body["name"] == "VIP"


def test_attach_rejects_an_invalid_name(auth_client: TestClient) -> None:
    """空・長すぎる名前は 422 を返すこと（TAG-08、CTAG-08、T-04）。"""
    _card_id, conversation_id = _create_conversation(auth_client)

    for name in ("", "   ", "あ" * 51):
        response = auth_client.post(f"/conversations/{conversation_id}/tags", json={"name": name})

        assert response.status_code == 422, f"{name!r}: {response.text}"


def test_attach_reuses_an_existing_tag(auth_client: TestClient) -> None:
    """同じ名前のタグを作り直さないこと（CTAG-09、CTAG-01、T-05）。

    名刺に付けたタグと同じ名前を会話に付けると、同じタグ（同じ ID）が使われる。
    語彙を共通にしているので、名前を変えれば両方に反映される。
    """
    card_id, conversation_id = _create_conversation(auth_client)
    on_card = auth_client.post(f"/cards/{card_id}/tags", json={"name": "在庫管理"})
    assert on_card.status_code == 201, on_card.text

    on_conversation = _attach(auth_client, conversation_id, "在庫管理")

    assert on_conversation["id"] == on_card.json()["id"]
    assert len(auth_client.get("/tags").json()) == 1, "同じ名前のタグが 2 つできている"


def test_tags_are_sorted_by_name(auth_client: TestClient) -> None:
    """タグが名前の順で返ること（CTAG-16、T-11）。"""
    _card_id, conversation_id = _create_conversation(auth_client)
    for name in ("在庫管理", "VIP", "二重入力"):
        _attach(auth_client, conversation_id, name)

    names = _conversation_tags(auth_client, conversation_id)

    assert names == sorted(names)


# ================================================================ 外す


def test_detach_returns_204_and_removes_it(auth_client: TestClient) -> None:
    """タグを外すと 204 で、会話の出力から消えること（CTAG-12、T-06）。"""
    _card_id, conversation_id = _create_conversation(auth_client)
    tag = _attach(auth_client, conversation_id, "二重入力")

    response = auth_client.delete(f"/conversations/{conversation_id}/tags/{tag['id']}")

    assert response.status_code == 204, response.text
    assert response.content == b""
    assert _conversation_tags(auth_client, conversation_id) == []


def test_detach_unattached_tag_returns_404(auth_client: TestClient) -> None:
    """付いていないタグを外すと 404 を返すこと（CTAG-13、T-07）。"""
    card_id, conversation_id = _create_conversation(auth_client)
    # 名刺にだけ付いているタグ（会話には付いていない）
    on_card = auth_client.post(f"/cards/{card_id}/tags", json={"name": "在庫管理"})
    tag_id = on_card.json()["id"]

    response = auth_client.delete(f"/conversations/{conversation_id}/tags/{tag_id}")

    assert response.status_code == 404, response.text
    assert response.json() == {"detail": f"タグが見つかりません (id={tag_id})"}


def test_detach_keeps_the_tag_itself(auth_client: TestClient) -> None:
    """外してもタグそのものは残ること（CTAG-12）。"""
    _card_id, conversation_id = _create_conversation(auth_client)
    tag = _attach(auth_client, conversation_id, "二重入力")

    auth_client.delete(f"/conversations/{conversation_id}/tags/{tag['id']}")

    assert [t["name"] for t in auth_client.get("/tags").json()] == ["二重入力"]


# ================================================================ 名刺のタグと混ざらない


def test_conversation_tags_do_not_mix_with_card_tags(auth_client: TestClient) -> None:
    """会話のタグと名刺のタグが混ざらないこと（CTAG-03、T-10）。"""
    card_id, conversation_id = _create_conversation(auth_client)
    auth_client.post(f"/cards/{card_id}/tags", json={"name": "名刺のタグ"})
    _attach(auth_client, conversation_id, "会話のタグ")

    card = auth_client.get(f"/cards/{card_id}").json()
    conversation = auth_client.get(f"/conversations/{conversation_id}").json()

    assert [tag["name"] for tag in card["tags"]] == ["名刺のタグ"]
    assert [tag["name"] for tag in conversation["tags"]] == ["会話のタグ"]


def test_detaching_a_conversation_tag_keeps_the_card_tag(auth_client: TestClient) -> None:
    """同じ名前でも、会話から外して名刺には残ること（CTAG-03）。"""
    card_id, conversation_id = _create_conversation(auth_client)
    on_card = auth_client.post(f"/cards/{card_id}/tags", json={"name": "在庫管理"})
    tag_id = on_card.json()["id"]
    _attach(auth_client, conversation_id, "在庫管理")

    auth_client.delete(f"/conversations/{conversation_id}/tags/{tag_id}")

    card = auth_client.get(f"/cards/{card_id}").json()
    assert [tag["name"] for tag in card["tags"]] == ["在庫管理"]
    assert _conversation_tags(auth_client, conversation_id) == []


def test_conversation_list_includes_tags(auth_client: TestClient) -> None:
    """一覧の各要素にもタグが入ること（CTAG-15、T-13）。"""
    card_id, conversation_id = _create_conversation(auth_client)
    _attach(auth_client, conversation_id, "二重入力")

    [listed] = auth_client.get(f"/cards/{card_id}/conversations").json()

    assert [tag["name"] for tag in listed["tags"]] == ["二重入力"]


def test_card_detail_includes_conversation_tags(auth_client: TestClient) -> None:
    """名刺の詳細に入る会話記録にも、タグが入ること（CTAG-15、T-14）。

    一覧（T-13）と別に確かめる理由:
        名刺の詳細は会話記録を入れ子で返す（CardDetailRead.conversations は
        ConversationSummaryRead）。読み込み方が一覧とは別の経路（app/crud/card.py の
        get_card_detail）なので、片方だけ直したときに気づけるようにする。
    """
    card_id, conversation_id = _create_conversation(auth_client)
    _attach(auth_client, conversation_id, "二重入力")

    card = auth_client.get(f"/cards/{card_id}")

    assert card.status_code == 200, card.text
    [conversation] = card.json()["conversations"]
    assert [tag["name"] for tag in conversation["tags"]] == ["二重入力"]


def test_deleting_the_conversation_keeps_the_tag(auth_client: TestClient) -> None:
    """会話記録を削除しても、タグ自体は残ること（CTAG-05、T-12）。"""
    _card_id, conversation_id = _create_conversation(auth_client)
    _attach(auth_client, conversation_id, "二重入力")

    removed = auth_client.delete(f"/conversations/{conversation_id}")

    assert removed.status_code == 204, removed.text
    assert [t["name"] for t in auth_client.get("/tags").json()] == ["二重入力"]


# ================================================================ 持ち主と認証


def test_other_users_conversation_is_404(auth_client: TestClient, client: TestClient) -> None:
    """他のユーザーの会話記録は 404 を返すこと（CTAG-14、T-08）。"""
    _card_id, conversation_id = _create_conversation(auth_client)
    tag = _attach(auth_client, conversation_id, "二重入力")
    other: LoggedInUser = log_in_new_user(client, "other-conversation-tags@example.com")

    attached = auth_client.post(
        f"/conversations/{conversation_id}/tags",
        json={"name": "よその人のタグ"},
        headers=other.headers,
    )
    detached = auth_client.delete(
        f"/conversations/{conversation_id}/tags/{tag['id']}", headers=other.headers
    )

    assert attached.status_code == 404, attached.text
    assert detached.status_code == 404, detached.text


def test_requires_login(auth_client: TestClient) -> None:
    """未ログインは、付けるときも外すときも 401 を返すこと（T-09）。

    外す側も確かめる理由（セルフレビューで気づいた）:
        付ける・外すは別のルータ関数で、それぞれが OwnedConversation を通して
        ログイン中のユーザーを確かめている。片方だけ試すと、もう片方から
        認証が外れても気づけない。
    """
    _card_id, conversation_id = _create_conversation(auth_client)
    tag = _attach(auth_client, conversation_id, "二重入力")

    attached = auth_client.post(
        f"/conversations/{conversation_id}/tags",
        json={"name": "重複データ"},
        headers={"Authorization": ""},
    )
    detached = auth_client.delete(
        f"/conversations/{conversation_id}/tags/{tag['id']}",
        headers={"Authorization": ""},
    )

    assert attached.status_code == 401, attached.text
    assert detached.status_code == 401, detached.text
    assert _conversation_tags(auth_client, conversation_id) == ["二重入力"], (
        "401 のときは何も変わらない"
    )
