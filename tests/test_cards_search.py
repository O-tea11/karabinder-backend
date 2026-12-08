"""GET /cards?q=...（名刺の検索）のテスト。

Issue #10 の完了条件と、仕様書 docs/specs/cards.md の CARD-21〜CARD-26 を確認する。
    - 氏名・よみ・会社名のいずれかに部分一致する名刺だけが返る
    - 英字の大文字と小文字を区別しない
    - q が空なら全件を返す
    - ページ分け（limit / offset）と併用できる
"""

from fastapi.testclient import TestClient


def _create(auth_client: TestClient, **fields: str) -> int:
    """名刺を 1 件登録して id を返す（テストの準備用）。"""
    response = auth_client.post("/cards", json=fields)
    assert response.status_code == 201
    card_id: int = response.json()["id"]
    return card_id


def _names(auth_client: TestClient, **params: str | int) -> list[str]:
    """検索して、返ってきた名刺の氏名を並び順のまま取り出す。"""
    response = auth_client.get("/cards", params=params)
    assert response.status_code == 200
    return [card["name"] for card in response.json()]


def _seed(auth_client: TestClient) -> None:
    """検索の確認に使う名刺を登録する。

    登録順が古い順になるので、一覧は逆順（山田商事 → 山田太郎）で返る。
    """
    _create(auth_client, name="山田太郎", name_kana="やまだたろう", company="株式会社サンプル")
    _create(auth_client, name="佐藤花子", name_kana="さとうはなこ", company="山田商事")


def test_search_matches_name(auth_client: TestClient) -> None:
    """氏名の部分一致で絞り込めること。"""
    _create(auth_client, name="山田太郎")
    _create(auth_client, name="佐藤花子")

    assert _names(auth_client, q="山田") == ["山田太郎"]


def test_search_matches_name_kana(auth_client: TestClient) -> None:
    """よみの部分一致で絞り込めること。

    名刺の氏名は漢字で入っているので、読みが分かっても漢字が
    分からない相手を探せるようにしている。
    """
    _create(auth_client, name="山田太郎", name_kana="やまだたろう")
    _create(auth_client, name="佐藤花子", name_kana="さとうはなこ")

    assert _names(auth_client, q="やまだ") == ["山田太郎"]


def test_search_matches_company(auth_client: TestClient) -> None:
    """会社名の部分一致で絞り込めること。"""
    _create(auth_client, name="山田太郎", company="株式会社サンプル")
    _create(auth_client, name="佐藤花子", company="テスト商事")

    assert _names(auth_client, q="サンプル") == ["山田太郎"]


def test_search_matches_any_of_the_three_fields(auth_client: TestClient) -> None:
    """3 つの項目の「どれかに一致」で返ること（and ではなく or）。

    「山田」は 1 件目の氏名、2 件目の会社名に含まれる。
    and で結合していると 0 件になる。
    """
    _seed(auth_client)

    # 一覧と同じ並び（新しい順）で返る
    assert _names(auth_client, q="山田") == ["佐藤花子", "山田太郎"]


def test_search_ignores_letter_case(auth_client: TestClient) -> None:
    """英字の大文字と小文字を区別しないこと（ILIKE による）。"""
    _create(auth_client, name="Yamada Taro", company="ACME Inc.")

    assert _names(auth_client, q="yamada") == ["Yamada Taro"]
    assert _names(auth_client, q="YAMADA") == ["Yamada Taro"]
    assert _names(auth_client, q="acme") == ["Yamada Taro"]


def test_search_matches_in_the_middle(auth_client: TestClient) -> None:
    """語の先頭でなく途中に含まれる場合も一致すること（前後の % による）。"""
    _create(auth_client, name="山田太郎", company="株式会社サンプル")

    assert _names(auth_client, q="式会社") == ["山田太郎"]


def test_search_does_not_search_other_fields(auth_client: TestClient) -> None:
    """氏名・よみ・会社名以外の項目は検索対象にしないこと（CARD-21）。

    全項目を対象にすると、「部長」で検索したときに役職が部長の人が
    全員返ってきて、絞り込みにならない。
    """
    _create(auth_client, name="山田太郎", job_title="部長", department="開発部", industry="製造")

    assert _names(auth_client, q="部長") == []
    assert _names(auth_client, q="開発部") == []
    assert _names(auth_client, q="製造") == []


def test_search_with_no_match_returns_empty_list(auth_client: TestClient) -> None:
    """一致する名刺が無ければ、空の配列が返ること（404 ではない）。"""
    _seed(auth_client)

    response = auth_client.get("/cards", params={"q": "存在しない会社"})

    assert response.status_code == 200
    assert response.json() == []


def test_search_with_empty_q_returns_all(auth_client: TestClient) -> None:
    """q が空文字なら全件を返すこと（CARD-24）。

    検索欄を空にした状態は「全件を見たい」であって、
    「空文字を含む名刺を探している」ではない。
    """
    _seed(auth_client)

    assert _names(auth_client, q="") == ["佐藤花子", "山田太郎"]


def test_search_with_whitespace_q_returns_all(auth_client: TestClient) -> None:
    """q が空白だけでも全件を返すこと。"""
    _seed(auth_client)

    assert _names(auth_client, q="   ") == ["佐藤花子", "山田太郎"]


def test_search_trims_surrounding_whitespace(auth_client: TestClient) -> None:
    """検索語の前後の空白は無視されること。

    入力欄からのコピー＆ペーストで空白が付くことがあるため。
    """
    _seed(auth_client)

    assert _names(auth_client, q="  山田太郎  ") == ["山田太郎"]


def test_search_treats_percent_as_a_character(auth_client: TestClient) -> None:
    """% を「任意の文字列」ではなく文字として扱うこと。

    打ち消していないと、q=% で全件が返ってしまう。
    利用者は「% を含む会社名」を探しているのであって、
    パターンを書いているつもりはない。
    """
    _create(auth_client, name="山田太郎", company="100%オーガニック")
    _create(auth_client, name="佐藤花子", company="株式会社サンプル")

    # % は文字として扱われるので、% を含む会社の 1 件だけが返る
    assert _names(auth_client, q="%") == ["山田太郎"]
    assert _names(auth_client, q="100%オ") == ["山田太郎"]


def test_search_treats_underscore_as_a_character(auth_client: TestClient) -> None:
    """_ を「任意の 1 文字」ではなく文字として扱うこと。

    打ち消していないと、q=山_太郎 が「山田太郎」に一致してしまう。
    """
    _create(auth_client, name="山田太郎")
    _create(auth_client, name="山_太郎")

    assert _names(auth_client, q="山_太郎") == ["山_太郎"]


def test_search_combines_with_pagination(auth_client: TestClient) -> None:
    """検索とページ分けを併用できること（CARD-25）。"""
    for i in range(1, 6):  # 山田 1〜5 の 5 件
        _create(auth_client, name=f"山田{i}")
    _create(auth_client, name="佐藤花子")  # 検索に引っかからない名刺

    # 新しい順なので 山田5, 山田4, ... の順になる
    assert _names(auth_client, q="山田", limit=2) == ["山田5", "山田4"]
    assert _names(auth_client, q="山田", limit=2, offset=2) == ["山田3", "山田2"]
    assert _names(auth_client, q="山田", limit=2, offset=4) == ["山田1"]
    # 絞り込んだ件数を超えた offset では空になる
    assert _names(auth_client, q="山田", offset=5) == []


def test_search_keeps_the_limit_rules(auth_client: TestClient) -> None:
    """検索時も limit の上限・下限の検証が効くこと。"""
    assert auth_client.get("/cards", params={"q": "山田", "limit": 101}).status_code == 422
    assert auth_client.get("/cards", params={"q": "山田", "limit": 0}).status_code == 422
    assert auth_client.get("/cards", params={"q": "山田", "offset": -1}).status_code == 422


def test_search_rejects_too_long_q(auth_client: TestClient) -> None:
    """q が 100 文字を超える場合は 422 が返ること（CARD-26）。

    極端に長い検索語は絞り込みの役に立たないうえ、
    全行に対する部分一致の比較を無駄に重くする。
    """
    response = auth_client.get("/cards", params={"q": "あ" * 101})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", "q"]

    # 100 文字ちょうどは通ること（境界値）
    assert auth_client.get("/cards", params={"q": "あ" * 100}).status_code == 200


def test_openapi_contains_q_parameter(auth_client: TestClient) -> None:
    """OpenAPI 仕様に q が載っていること（フロントの型生成の前提）。"""
    schema = auth_client.get("/openapi.json").json()

    params = {p["name"]: p for p in schema["paths"]["/cards"]["get"]["parameters"]}

    assert params["q"]["in"] == "query"
    assert params["q"]["required"] is False
    # 省略できる（null を許す）形になっていること
    assert {"type": "string", "maxLength": 100} in params["q"]["schema"]["anyOf"]
