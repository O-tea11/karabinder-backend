"""DELETE /cards/{id}（名刺の削除）のテスト。

Issue #9 の完了条件を確認する。
    - DELETE /cards/{id} で 204 が返り、その後の GET /cards/{id} は 404
    - 存在しない id では 404
"""

from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.card import Card


def _create(client: TestClient, name: str = "山田太郎") -> int:
    response = client.post("/cards", json={"name": name})
    assert response.status_code == 201
    card_id: int = response.json()["id"]
    return card_id


def test_delete_card_returns_204_with_empty_body(client: TestClient) -> None:
    """削除できると 204 が返り、本文が空であること。

    204 は「成功した。返す本文は無い」という意味なので、
    本文に何か入っていると仕様と食い違う。
    """
    card_id = _create(client)

    response = client.delete(f"/cards/{card_id}")

    assert response.status_code == 204
    assert response.content == b""


def test_delete_card_then_get_returns_404(client: TestClient) -> None:
    """削除したあとの取得が 404 になること（Issue #9 の完了条件）。"""
    card_id = _create(client)

    assert client.delete(f"/cards/{card_id}").status_code == 204
    assert client.get(f"/cards/{card_id}").status_code == 404


def test_delete_card_removes_row_from_db(client: TestClient, db_session: Session) -> None:
    """DB から行が消えていること（物理削除）。

    レスポンスだけを見ていると、「204 を返すだけで消していない」実装でも
    テストが通ってしまうため、DB を読み直して確認する。
    論理削除（deleted_at を立てる）になっていた場合も、ここで気づける。
    """
    card_id = _create(client)

    client.delete(f"/cards/{card_id}")

    # 識別マップ（セッション内のキャッシュ）を捨てて DB から読み直させる
    db_session.expire_all()
    assert db_session.get(Card, card_id) is None
    assert db_session.scalars(select(Card).where(Card.id == card_id)).all() == []


def test_delete_card_removes_it_from_list(client: TestClient) -> None:
    """削除した名刺が一覧に出てこなくなること。"""
    keep_id = _create(client, "残す人")
    delete_id = _create(client, "消す人")

    client.delete(f"/cards/{delete_id}")

    ids = [card["id"] for card in client.get("/cards").json()]
    assert keep_id in ids
    assert delete_id not in ids


def test_delete_card_not_found_returns_404(client: TestClient) -> None:
    """存在しない id では 404 が返ること。

    「消えている」結果は同じなので 204 を返す考え方（冪等性を重視する立場）
    もあるが、社内ツールで id を手で指定する場面があるため、
    打ち間違いに気づける 404 を選んだ。
    """
    response = client.delete("/cards/999999")

    assert response.status_code == 404
    assert "999999" in response.json()["detail"]


def test_delete_card_twice_returns_404(client: TestClient) -> None:
    """同じ名刺を 2 回削除すると、2 回目は 404 になること。"""
    card_id = _create(client)

    assert client.delete(f"/cards/{card_id}").status_code == 204
    assert client.delete(f"/cards/{card_id}").status_code == 404


def test_delete_card_with_non_numeric_id_returns_422(client: TestClient) -> None:
    """id が数値でない場合は 422 が返ること（404 ではない）。"""
    response = client.delete("/cards/abc")

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["path", "card_id"]


def test_delete_card_does_not_affect_other_cards(client: TestClient) -> None:
    """削除が他の名刺に影響しないこと。"""
    ids = [_create(client, f"{i}番目") for i in range(3)]

    client.delete(f"/cards/{ids[1]}")

    assert client.get(f"/cards/{ids[0]}").status_code == 200
    assert client.get(f"/cards/{ids[1]}").status_code == 404
    assert client.get(f"/cards/{ids[2]}").status_code == 200


def test_delete_card_removed_by_someone_else_returns_404(
    client: TestClient, db_session: Session
) -> None:
    """取得してから削除するまでの間に行が消えていた場合も 404 になること。

    何を再現しているか:
        2 人が同じ名刺を同時に消そうとした状況。
        route は get_card で存在を確認してから DELETE するため、
        その間に行が消えると DELETE 文が 0 行に一致し、
        SQLAlchemy が StaleDataError を投げる。
        対処しないと 500（サーバーの不具合）になってしまう。

    再現の仕組み:
        生の SQL で行だけを消す。ORM を通さないので、Card オブジェクトは
        セッションの識別マップ（キャッシュ）に残ったままになる。
        そのため get_card は「まだある」と判断し、DELETE の段階で
        初めて食い違いが分かる、という本番と同じ順序になる。
    """
    card_id = _create(client)
    db_session.execute(text("DELETE FROM cards WHERE id = :card_id"), {"card_id": card_id})

    response = client.delete(f"/cards/{card_id}")

    assert response.status_code == 404


def test_update_card_removed_by_someone_else_returns_404(
    client: TestClient, db_session: Session
) -> None:
    """編集の途中で行が消えていた場合も、500 ではなく 404 になること。

    PR #38 のセルフレビューで挙げた指摘への対応。
    削除が実装されたことで到達可能になったため、ここで一緒に確認する。
    """
    card_id = _create(client)
    db_session.execute(text("DELETE FROM cards WHERE id = :card_id"), {"card_id": card_id})

    response = client.patch(f"/cards/{card_id}", json={"company": "新しい会社"})

    assert response.status_code == 404


def test_openapi_contains_cards_delete(client: TestClient) -> None:
    """OpenAPI 仕様に DELETE が載っていること（フロントの型生成の前提）。"""
    schema = client.get("/openapi.json").json()

    delete_op = schema["paths"]["/cards/{card_id}"]["delete"]
    assert "204" in delete_op["responses"]
    assert "404" in delete_op["responses"]
    # 204 は本文を持たないので、content が付かないこと
    assert "content" not in delete_op["responses"]["204"]
