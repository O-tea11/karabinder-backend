"""GET /cards と GET /cards/{id}（名刺の取得）のテスト。

Issue #7 の完了条件を確認する。
    - GET /cards が新しい順（created_at の降順）で配列を返す
    - limit（既定 50・上限 100）と offset でページ分けできる
    - GET /cards/{id} が 1 件を返し、存在しない id では 404 が返る
    - 0 件・複数件・ページ分け・404 を確認する

ファイルを test_cards.py と分けている理由:
    1 ファイルに登録と取得を混ぜると、どのテストがどの Issue の
    完了条件に対応するのかが追いにくくなる。
    pytest は tests/ 以下の test_*.py を自動で集めるので、
    ファイルを増やしても設定の変更は要らない。
"""

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models.card import Card
from app.models.person import Person
from tests.auth_helpers import LoggedInUser


def _create(auth_client: TestClient, name: str, **fields: str) -> int:
    """テストの準備として名刺を 1 件登録し、その id を返す。

    API 経由で作る理由:
        DB に直接 INSERT しても準備はできるが、API 経由にしておくと
        「登録 → 取得」という実際の使われ方と同じ経路を通る。
        登録側の仕様が変わったときに、ここも一緒に壊れて気づける。

    先頭が _ の関数は pytest がテストとして集めない（test_ で始まらないため）。
    """
    response = auth_client.post("/cards", json={"name": name, **fields})
    assert response.status_code == 201
    card_id: int = response.json()["id"]
    return card_id


def test_list_cards_returns_empty_list(auth_client: TestClient) -> None:
    """1 件も登録されていないときは、空の配列が返ること。

    0 件は 404 ではない。「一覧」という資源は存在していて、
    その中身が空であるだけなので 200 と [] が正しい。
    フロントも「空の配列が返る」前提なら、分岐を 1 つ減らせる。
    """
    response = auth_client.get("/cards")

    assert response.status_code == 200
    assert response.json() == []


def test_list_cards_returns_newest_first(auth_client: TestClient) -> None:
    """登録した名刺が、新しい順に並んで返ること。"""
    _create(auth_client, "1番目")
    _create(auth_client, "2番目")
    _create(auth_client, "3番目")

    response = auth_client.get("/cards")

    assert response.status_code == 200
    names = [card["name"] for card in response.json()]
    # 同じトランザクション内で登録しているため created_at は全て同じ値になる。
    # それでも順番が確定するのは、crud 側で id の降順を 2 番目の基準に
    # 入れているため（この並びが崩れるとページ分けで重複・取りこぼしが出る）
    assert names == ["3番目", "2番目", "1番目"]


def test_list_cards_pagination(auth_client: TestClient) -> None:
    """limit と offset でページ分けできること。"""
    for i in range(1, 6):  # 1〜5 の 5 件
        _create(auth_client, f"{i}番目")

    first_page = auth_client.get("/cards", params={"limit": 2, "offset": 0}).json()
    second_page = auth_client.get("/cards", params={"limit": 2, "offset": 2}).json()
    third_page = auth_client.get("/cards", params={"limit": 2, "offset": 4}).json()

    assert [card["name"] for card in first_page] == ["5番目", "4番目"]
    assert [card["name"] for card in second_page] == ["3番目", "2番目"]
    # 最後のページは残り 1 件だけ（limit に足りなくても、あるものだけ返る）
    assert [card["name"] for card in third_page] == ["1番目"]

    # ページをまたいで同じ名刺が現れないこと（並び順が安定している証拠）
    all_ids = [card["id"] for card in first_page + second_page + third_page]
    assert len(all_ids) == len(set(all_ids)) == 5


def test_list_cards_offset_beyond_total_returns_empty(auth_client: TestClient) -> None:
    """件数を超えた offset では、空の配列が返ること（エラーにはしない）。"""
    _create(auth_client, "山田太郎")

    response = auth_client.get("/cards", params={"offset": 100})

    assert response.status_code == 200
    assert response.json() == []


def test_list_cards_rejects_limit_over_100(auth_client: TestClient) -> None:
    """limit が上限 100 を超える場合は 422 が返ること。

    DB とメモリへの負荷を防ぐため、Query(le=100) で制限している。
    検証はこのエンドポイントの関数に入る前に行われる。
    """
    response = auth_client.get("/cards", params={"limit": 101})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", "limit"]


def test_list_cards_rejects_invalid_values(auth_client: TestClient) -> None:
    """limit が 0 以下、offset が負、数値でない場合は 422 が返ること。"""
    assert auth_client.get("/cards", params={"limit": 0}).status_code == 422
    assert auth_client.get("/cards", params={"offset": -1}).status_code == 422
    assert auth_client.get("/cards", params={"limit": "abc"}).status_code == 422


def test_list_cards_default_limit_is_50(
    auth_client: TestClient, db_session: Session, logged_in_user: LoggedInUser
) -> None:
    """limit を指定しない場合、既定の 50 件で区切られること。

    51 件を登録して 50 件しか返らないことを確認する。
    API 経由で 51 回登録すると遅いので、ここは DB に直接入れる。
    db_session はテスト終了時に巻き戻るため、後片付けは不要。
    """
    # 名刺は必ずどれか 1 人に属するので、名刺 1 枚につき人物も 1 人作る
    # （docs/specs/people.md PSN-02・PSN-11）
    people = [Person(owner_id=logged_in_user.id) for _ in range(51)]
    db_session.add_all(people)
    db_session.flush()
    db_session.add_all(
        [
            Card(name=f"名刺{i}", owner_id=logged_in_user.id, person_id=person.id)
            for i, person in enumerate(people)
        ]
    )
    db_session.flush()  # INSERT を発行する（commit はしない）

    response = auth_client.get("/cards")

    assert response.status_code == 200
    assert len(response.json()) == 50


def test_get_card_returns_one(auth_client: TestClient) -> None:
    """id を指定して 1 件取得できること。"""
    card_id = _create(auth_client, "山田太郎", company="株式会社サンプル")

    response = auth_client.get(f"/cards/{card_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == card_id
    assert body["name"] == "山田太郎"
    assert body["company"] == "株式会社サンプル"
    assert body["created_at"] is not None


def test_get_card_not_found_returns_404(auth_client: TestClient) -> None:
    """存在しない id では 404 が返ること。"""
    response = auth_client.get("/cards/999999")

    assert response.status_code == 404
    # 原因が分かるメッセージを返していること
    assert "999999" in response.json()["detail"]


def test_get_card_with_non_numeric_id_returns_422(auth_client: TestClient) -> None:
    """id が数値でない場合は 422 が返ること。

    404 ではなく 422 になるのは、「探したが無かった」のではなく
    「リクエストの形式が仕様に合っていない」ため。
    card_id: int という型注釈から FastAPI が判断する。
    """
    response = auth_client.get("/cards/abc")

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["path", "card_id"]


def test_openapi_contains_cards_get(auth_client: TestClient) -> None:
    """OpenAPI 仕様に GET の情報が載っていること（フロントの型生成の前提）。"""
    schema = auth_client.get("/openapi.json").json()

    # 一覧: 配列を返すこと、limit と offset がクエリとして載ること
    list_op = schema["paths"]["/cards"]["get"]
    list_schema = list_op["responses"]["200"]["content"]["application/json"]["schema"]
    assert list_schema["type"] == "array"
    assert list_schema["items"]["$ref"].endswith("/CardRead")
    query_params = {param["name"]: param for param in list_op["parameters"]}
    assert query_params["limit"]["in"] == "query"
    assert query_params["limit"]["schema"]["maximum"] == 100
    assert query_params["limit"]["schema"]["default"] == 50
    assert query_params["offset"]["schema"]["default"] == 0

    # 1 件取得: 404 が仕様に載っていること（raise HTTPException は
    # 型注釈に現れないので、responses に明示しないと出てこない）
    detail_op = schema["paths"]["/cards/{card_id}"]["get"]
    assert "404" in detail_op["responses"]


def test_openapi_documents_health_db_503(auth_client: TestClient) -> None:
    """/health/db の 503 が OpenAPI に載っていること。

    Phase 2 の時点では、raise HTTPException が OpenAPI に反映されず
    /docs に 503 が出ていなかった。responses に明示して解消した。
    """
    schema = auth_client.get("/openapi.json").json()

    assert "503" in schema["paths"]["/health/db"]["get"]["responses"]
