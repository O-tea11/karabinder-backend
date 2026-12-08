"""PATCH /cards/{id}（名刺の編集）のテスト。

Issue #8 の完了条件を確認する。
    - 送った項目だけが更新され、送らなかった項目は変わらない
    - updated_at が更新される
    - 氏名を空にしようとすると 422、存在しない id では 404
"""

from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models.card import Card


def _create_full(auth_client: TestClient) -> dict[str, object]:
    """全項目が埋まった名刺を 1 件作り、そのレスポンスを返す。

    「送らなかった項目が変わらない」ことを確かめるには、
    最初から値が入っている名刺が必要になる。
    """
    response = auth_client.post(
        "/cards",
        json={
            "name": "山田太郎",
            "name_kana": "やまだたろう",
            "company": "株式会社サンプル",
            "department": "開発部",
            "job_title": "部長",
            "phone": "03-1234-5678",
            "email": "yamada@example.com",
            "industry": "製造",
            "image_url": "https://example.com/cards/1.jpg",
            "captured_at": "2026-12-08T10:30:00+09:00",
        },
    )
    assert response.status_code == 201
    body: dict[str, object] = response.json()
    return body


def test_update_only_sent_field(auth_client: TestClient) -> None:
    """送った項目だけが更新され、送らなかった項目は変わらないこと。

    これが PATCH の核心。model_dump(exclude_unset=True) を忘れると、
    送らなかった項目が None で上書きされ、このテストが落ちる。
    """
    created = _create_full(auth_client)
    card_id = created["id"]

    response = auth_client.patch(f"/cards/{card_id}", json={"company": "新しい会社"})

    assert response.status_code == 200
    body = response.json()

    # 送った項目は変わっている
    assert body["company"] == "新しい会社"

    # 送らなかった項目は、すべて元の値のまま
    for field in (
        "name",
        "name_kana",
        "department",
        "job_title",
        "phone",
        "email",
        "industry",
        "image_url",
        "captured_at",
    ):
        assert body[field] == created[field], f"{field} が変わってしまっている"

    # id と created_at は編集で変わらない
    assert body["id"] == card_id
    assert body["created_at"] == created["created_at"]


def test_update_persists_to_db(auth_client: TestClient, db_session: Session) -> None:
    """更新が DB の行に反映されていること。

    レスポンスだけを見ていると、「返しているだけで UPDATE していない」
    実装でもテストが通ってしまうため、DB を読み直して確認する。
    """
    created = _create_full(auth_client)
    card_id = created["id"]

    auth_client.patch(f"/cards/{card_id}", json={"job_title": "本部長"})

    # 識別マップ（セッション内のキャッシュ）を捨てて、DB から読み直させる
    db_session.expire_all()
    card = db_session.get(Card, card_id)

    assert card is not None
    assert card.job_title == "本部長"
    assert card.name == "山田太郎"  # 他の項目は変わっていない


def test_update_with_multiple_fields(auth_client: TestClient) -> None:
    """複数の項目をまとめて更新できること。"""
    created = _create_full(auth_client)

    response = auth_client.patch(
        f"/cards/{created['id']}",
        json={"name": "山田花子", "department": "営業部", "industry": "商社"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "山田花子"
    assert body["department"] == "営業部"
    assert body["industry"] == "商社"
    assert body["company"] == created["company"]  # 送っていないので元のまま


def test_update_can_clear_optional_field_with_null(auth_client: TestClient) -> None:
    """null を送れば、任意の項目は空にできること。

    PATCH では「省略」と「null を送る」を区別する必要がある。
        {}                  → 何も変えない
        {"company": null}   → 会社名を消す
    exclude_unset=True は「渡されたかどうか」で判断するので、
    明示的に送られた null は更新対象になる。
    """
    created = _create_full(auth_client)

    response = auth_client.patch(f"/cards/{created['id']}", json={"company": None})

    assert response.status_code == 200
    assert response.json()["company"] is None
    # 他の項目は消えていない
    assert response.json()["name"] == "山田太郎"


def test_update_with_empty_body_changes_nothing(auth_client: TestClient) -> None:
    """空の JSON を送っても 200 で、何も変わらないこと。

    更新する項目がないため、SQLAlchemy は UPDATE 文を発行しない。
    エラーにはしない（「変更なし」は異常ではない）。
    """
    created = _create_full(auth_client)

    response = auth_client.patch(f"/cards/{created['id']}", json={})

    assert response.status_code == 200
    body = response.json()
    for field, value in created.items():
        assert body[field] == value


def test_update_refreshes_updated_at(auth_client: TestClient, db_session: Session) -> None:
    """編集で updated_at が更新されること。

    テストの中では created_at と「同じ値」になる点に注意:
        updated_at は onupdate=func.now() で入る。PostgreSQL の now() は
        トランザクションの開始時刻を返すため（Issue #7 で扱った性質）、
        このテストのように「登録と編集が同じトランザクション」の場合、
        created_at と updated_at は同じ値になる。

        実際のサーバーではリクエストごとにトランザクションが分かれるので、
        編集すると updated_at は created_at より後になる。
        これは手動確認で検証した（docs の 5.5 を参照）。

    ここで確認するのは「UPDATE 文に updated_at が含まれていること」:
        updated_at を意図的に過去の値にしてから編集し、
        その値が上書きされることを見る。
        onupdate を消すと、この過去の値が残るのでテストが落ちる。
    """
    created = _create_full(auth_client)
    card_id = int(str(created["id"]))

    # updated_at を過去の値に書き換えておく
    past = datetime.fromisoformat("2020-01-01T00:00:00+00:00")
    card = db_session.get(Card, card_id)
    assert card is not None
    card.updated_at = past
    db_session.flush()

    response = auth_client.patch(f"/cards/{card_id}", json={"company": "新しい会社"})

    assert response.status_code == 200
    assert datetime.fromisoformat(str(response.json()["updated_at"])) > past


def test_update_with_empty_name_returns_422(auth_client: TestClient) -> None:
    """氏名を空文字にしようとすると 422 が返ること。"""
    created = _create_full(auth_client)

    response = auth_client.patch(f"/cards/{created['id']}", json={"name": ""})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "name"]


def test_update_with_whitespace_name_returns_422(auth_client: TestClient) -> None:
    """氏名を空白だけにしようとすると 422 が返ること。"""
    response = auth_client.patch(f"/cards/{_create_full(auth_client)['id']}", json={"name": "   "})

    assert response.status_code == 422


def test_update_with_null_name_returns_422(auth_client: TestClient) -> None:
    """氏名に null を送ると 422 が返ること。

    name は NOT NULL の列なので、ここで弾かないと UPDATE が失敗し、
    原因の分からない 500 になる。
    型注釈（str | None）だけでは null を防げないため、
    field_validator で明示的に拒否している。
    """
    created = _create_full(auth_client)

    response = auth_client.patch(f"/cards/{created['id']}", json={"name": None})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "name"]


def test_update_with_too_long_name_returns_422(auth_client: TestClient) -> None:
    """氏名が 255 文字を超える場合は 422 が返ること（境界値も確認）。"""
    card_id = _create_full(auth_client)["id"]

    assert auth_client.patch(f"/cards/{card_id}", json={"name": "あ" * 256}).status_code == 422
    assert auth_client.patch(f"/cards/{card_id}", json={"name": "あ" * 255}).status_code == 200


def test_update_not_found_returns_404(auth_client: TestClient) -> None:
    """存在しない id では 404 が返ること（新規作成はしない）。"""
    response = auth_client.patch("/cards/999999", json={"company": "新しい会社"})

    assert response.status_code == 404
    assert "999999" in response.json()["detail"]


def test_update_strips_whitespace(auth_client: TestClient) -> None:
    """前後の空白が取り除かれて保存されること。"""
    created = _create_full(auth_client)

    response = auth_client.patch(f"/cards/{created['id']}", json={"company": "  新しい会社  "})

    assert response.status_code == 200
    assert response.json()["company"] == "新しい会社"


def test_openapi_contains_cards_patch(auth_client: TestClient) -> None:
    """OpenAPI 仕様に PATCH が載っていること（フロントの型生成の前提）。"""
    schema = auth_client.get("/openapi.json").json()

    patch_op = schema["paths"]["/cards/{card_id}"]["patch"]
    body_ref = patch_op["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    assert body_ref.endswith("/CardUpdate")
    assert "404" in patch_op["responses"]

    # CardUpdate は全項目が任意（required が無い）
    card_update = schema["components"]["schemas"]["CardUpdate"]
    assert "required" not in card_update
