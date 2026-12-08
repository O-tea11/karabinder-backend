"""DELETE /cards/{id}（名刺の削除）のテスト。

Issue #9 の完了条件を確認する。
    - DELETE /cards/{id} で 204 が返り、その後の GET /cards/{id} は 404
    - 存在しない id では 404
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import SAWarning
from sqlalchemy.orm import Session

from app.crud import card as crud_card
from app.models.card import Card


def _create(auth_client: TestClient, name: str = "山田太郎") -> int:
    response = auth_client.post("/cards", json={"name": name})
    assert response.status_code == 201
    card_id: int = response.json()["id"]
    return card_id


def test_delete_card_returns_204_with_empty_body(auth_client: TestClient) -> None:
    """削除できると 204 が返り、本文が空であること。

    204 は「成功した。返す本文は無い」という意味なので、
    本文に何か入っていると仕様と食い違う。
    """
    card_id = _create(auth_client)

    response = auth_client.delete(f"/cards/{card_id}")

    assert response.status_code == 204
    assert response.content == b""


def test_delete_card_then_get_returns_404(auth_client: TestClient) -> None:
    """削除したあとの取得が 404 になること（Issue #9 の完了条件）。"""
    card_id = _create(auth_client)

    assert auth_client.delete(f"/cards/{card_id}").status_code == 204
    assert auth_client.get(f"/cards/{card_id}").status_code == 404


def test_delete_card_removes_row_from_db(auth_client: TestClient, db_session: Session) -> None:
    """DB から行が消えていること（物理削除）。

    レスポンスだけを見ていると、「204 を返すだけで消していない」実装でも
    テストが通ってしまうため、DB を読み直して確認する。
    論理削除（deleted_at を立てる）になっていた場合も、ここで気づける。
    """
    card_id = _create(auth_client)

    auth_client.delete(f"/cards/{card_id}")

    # 識別マップ（セッション内のキャッシュ）を捨てて DB から読み直させる
    db_session.expire_all()
    assert db_session.get(Card, card_id) is None
    assert db_session.scalars(select(Card).where(Card.id == card_id)).all() == []


def test_delete_card_removes_it_from_list(auth_client: TestClient) -> None:
    """削除した名刺が一覧に出てこなくなること。"""
    keep_id = _create(auth_client, "残す人")
    delete_id = _create(auth_client, "消す人")

    auth_client.delete(f"/cards/{delete_id}")

    ids = [card["id"] for card in auth_client.get("/cards").json()]
    assert keep_id in ids
    assert delete_id not in ids


def test_delete_card_not_found_returns_404(auth_client: TestClient) -> None:
    """存在しない id では 404 が返ること。

    「消えている」結果は同じなので 204 を返す考え方（冪等性を重視する立場）
    もあるが、社内ツールで id を手で指定する場面があるため、
    打ち間違いに気づける 404 を選んだ。
    """
    response = auth_client.delete("/cards/999999")

    assert response.status_code == 404
    assert "999999" in response.json()["detail"]


def test_delete_card_twice_returns_404(auth_client: TestClient) -> None:
    """同じ名刺を 2 回削除すると、2 回目は 404 になること。"""
    card_id = _create(auth_client)

    assert auth_client.delete(f"/cards/{card_id}").status_code == 204
    assert auth_client.delete(f"/cards/{card_id}").status_code == 404


def test_delete_card_with_non_numeric_id_returns_422(auth_client: TestClient) -> None:
    """id が数値でない場合は 422 が返ること（404 ではない）。"""
    response = auth_client.delete("/cards/abc")

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["path", "card_id"]


def test_delete_card_does_not_affect_other_cards(auth_client: TestClient) -> None:
    """削除が他の名刺に影響しないこと。"""
    ids = [_create(auth_client, f"{i}番目") for i in range(3)]

    auth_client.delete(f"/cards/{ids[1]}")

    assert auth_client.get(f"/cards/{ids[0]}").status_code == 200
    assert auth_client.get(f"/cards/{ids[1]}").status_code == 404
    assert auth_client.get(f"/cards/{ids[2]}").status_code == 200


def _stale_card(auth_client: TestClient, db_session: Session) -> Card:
    """「route が存在を確認した直後に行が消えた」状態の Card を作る。

    何を再現したいか:
        route は get_card で存在を確認してから DELETE / UPDATE する。
        その 2 つの文の間に別のトランザクションが同じ行を削除して
        コミットすると、こちらの文は 0 行に一致し、SQLAlchemy が
        StaleDataError を投げる。対処しないと 500 になる。

    なぜ「生の SQL で消すだけ」では、この状態にならないのか:
        get_db は 1 リクエストの最後に Session を close する。
        close はセッションが抱えていたオブジェクトをすべて切り離すため、
        次のリクエストでは識別マップ（キャッシュ）が空の状態から始まる。
        つまり get_card は必ず DB に SELECT を発行し、
        行が無ければ素直に None を返す。
        その場合は存在確認の分岐で 404 になり、StaleDataError までは届かない。

        （「利用者が編集画面を開いたまま、別の人が削除した」という状況も
        これに当たる。リクエストをまたぐと必ず SELECT が走るので、
        存在確認だけで 404 になる。）

    そこでこの関数は、
        1. テスト側のセッションに Card を読み込む（＝「まだある」と見える）
        2. 生の SQL で行だけを消す
    の 2 段で、1 リクエストの中で起きる食い違いを作る。
    呼び出し側はこのオブジェクトを get_card の戻り値に差し替える。
    """
    card_id = _create(auth_client)
    card = db_session.get(Card, card_id)
    assert card is not None
    db_session.execute(text("DELETE FROM cards WHERE id = :card_id"), {"card_id": card_id})
    return card


def test_delete_card_vanished_after_the_check_returns_204(
    auth_client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存在を確認した直後に行が消えていた場合、204 が返ること。

    DELETE 文が 0 行に一致しても、SQLAlchemy は例外を投げず
    警告（SAWarning）を出すだけで処理を続ける。
    編集（次のテスト）が StaleDataError で 404 になるのと対応が違うのは、
    SQLAlchemy の挙動そのものが UPDATE と DELETE で違うため。

    204 のままにしている理由:
        利用者の目的（この名刺を消す）は結果として達成されている。
        誰が消したにせよ、もうその名刺は存在しない。

    monkeypatch を使う理由:
        存在確認と DELETE の間に別のトランザクションを割り込ませることは、
        テストが 1 つのトランザクションの中で動いている以上できない
        （テスト内で INSERT した行は、まだコミットされていないので
        他の接続からは見えず、消すこともできない）。

        そこで get_card の戻り値だけを「行が消えた Card」に差し替えて、
        route から見た状況を同じにする。
        monkeypatch はテストの終了時に自動で元に戻すので、
        他のテストには影響しない。
    """
    stale_card = _stale_card(auth_client, db_session)

    def fake_get_card(db: Session, card_id: int, *, owner_id: int) -> Card:
        return stale_card

    monkeypatch.setattr(crud_card, "get_card", fake_get_card)

    # 警告が出ること自体も仕様として押さえる（出なくなったら挙動が変わった合図）
    with pytest.warns(SAWarning, match="expected to delete 1 row"):
        response = auth_client.delete(f"/cards/{stale_card.id}")

    assert response.status_code == 204


def test_update_card_vanished_after_the_check_returns_404(
    auth_client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """編集では、確認した直後に行が消えていると 404 になること。

    UPDATE 文が 0 行に一致すると SQLAlchemy は StaleDataError を投げる。
    対処しないと 500（サーバーの不具合）になってしまうので、
    route で捕まえて 404 に翻訳している。

    PR #38 のセルフレビューで挙げた指摘への対応。
    削除が実装されたことで到達可能になったため、ここで一緒に確認する。
    """
    stale_card = _stale_card(auth_client, db_session)

    def fake_get_card(db: Session, card_id: int, *, owner_id: int) -> Card:
        return stale_card

    monkeypatch.setattr(crud_card, "get_card", fake_get_card)

    response = auth_client.patch(f"/cards/{stale_card.id}", json={"company": "新しい会社"})

    assert response.status_code == 404


def test_delete_card_whose_row_is_already_gone_returns_404(
    auth_client: TestClient, db_session: Session
) -> None:
    """生の SQL で行だけが消されていた場合も 404 になること。

    こちらは StaleDataError ではなく、存在確認（get_card が None）で
    弾かれる経路を通る。上の 2 本とどちらの経路を通るかが違うので、
    両方残している。
    """
    card_id = _create(auth_client)
    db_session.execute(text("DELETE FROM cards WHERE id = :card_id"), {"card_id": card_id})

    response = auth_client.delete(f"/cards/{card_id}")

    assert response.status_code == 404


def test_openapi_contains_cards_delete(auth_client: TestClient) -> None:
    """OpenAPI 仕様に DELETE が載っていること（フロントの型生成の前提）。"""
    schema = auth_client.get("/openapi.json").json()

    delete_op = schema["paths"]["/cards/{card_id}"]["delete"]
    assert "204" in delete_op["responses"]
    assert "404" in delete_op["responses"]
    # 204 は本文を持たないので、content が付かないこと
    assert "content" not in delete_op["responses"]["204"]
