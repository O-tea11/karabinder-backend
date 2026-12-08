"""POST /cards（名刺の登録）のテスト。

Issue #6 の完了条件を確認する。
    - 氏名だけを送ると 201 で登録され、id と created_at を含む名刺が返る
    - 氏名が空、または 255 文字を超える場合は 422 が返る
"""

from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.card import Card


def test_create_card_with_name_only(auth_client: TestClient) -> None:
    """氏名だけで登録でき、201 と登録結果が返ること。"""
    response = auth_client.post("/cards", json={"name": "山田太郎"})

    assert response.status_code == 201

    body = response.json()
    assert body["name"] == "山田太郎"
    # DB が採番・記録する値が入っていること
    assert isinstance(body["id"], int)
    assert body["created_at"] is not None
    assert body["updated_at"] is not None
    # 送らなかった項目は null になる（CardBase の default=None）
    assert body["company"] is None
    assert body["captured_at"] is None


def test_create_card_with_all_fields(auth_client: TestClient) -> None:
    """全項目を送ったときに、そのまま保存されて返ること。"""
    payload = {
        "name": "佐藤花子",
        "name_kana": "さとうはなこ",
        "company": "株式会社サンプル",
        "department": "開発部",
        "job_title": "部長",
        "phone": "03-1234-5678",
        "email": "sato@example.com",
        "industry": "製造",
        "image_url": "https://example.com/cards/1.jpg",
        "captured_at": "2026-12-08T10:30:00+09:00",
    }

    response = auth_client.post("/cards", json=payload)

    assert response.status_code == 201

    body = response.json()
    for key, value in payload.items():
        if key == "captured_at":
            continue  # 日時は表記が UTC に正規化されるので別に確認する
        assert body[key] == value

    # +09:00 で送った時刻が、同じ瞬間を指す値として保存されていること。
    # 文字列で比較しないのは、PostgreSQL が timestamptz を返すときの表記が
    # サーバーのタイムゾーン設定で変わるため（UTC なら +00:00、
    # Asia/Tokyo 設定のサーバーなら +09:00 で返る）。
    # どちらも同じ瞬間なので、datetime に戻してから比べる。
    assert datetime.fromisoformat(body["captured_at"]) == datetime.fromisoformat(
        payload["captured_at"]
    )


def test_create_card_persists_row(auth_client: TestClient, db_session: Session) -> None:
    """API 経由の登録が、実際に DB の行として存在すること。

    レスポンスの JSON だけを見ていると、「返しているだけで保存されていない」
    実装でもテストが通ってしまう。DB を直接確認することで、
    INSERT と commit が行われていることまで検証する。
    """
    response = auth_client.post("/cards", json={"name": "鈴木一郎", "company": "テスト商事"})
    card_id = response.json()["id"]

    # expire_all() を呼ぶ理由:
    #     auth_client と db_session は同じ Session を共有しており、
    #     expire_on_commit=False なので、登録された Card は
    #     「識別マップ」（セッション内のキャッシュ）に残っている。
    #     この状態で db_session.get() を呼ぶと、SQL を発行せずに
    #     メモリ上のオブジェクトが返ってしまい、
    #     「本当に DB に行があるか」を確かめられない。
    #     expire_all() で全オブジェクトを期限切れにすると、
    #     次のアクセスで必ず DB に SELECT が飛ぶ。
    db_session.expire_all()

    # auth_client と db_session は同じトランザクションを共有しているので、
    # API が登録した行をここから読める
    card = db_session.get(Card, card_id)

    assert card is not None
    assert card.name == "鈴木一郎"
    assert card.company == "テスト商事"

    # 件数も確認する（このテストで登録した 1 件だけが見える）
    cards = db_session.scalars(select(Card).where(Card.name == "鈴木一郎")).all()
    assert len(cards) == 1


def test_create_card_without_name_returns_422(auth_client: TestClient) -> None:
    """氏名を送らない場合は 422 が返ること。"""
    response = auth_client.post("/cards", json={"company": "株式会社サンプル"})

    assert response.status_code == 422
    # どの項目が問題かが分かる形で返る（FastAPI が自動で組み立てる）
    assert response.json()["detail"][0]["loc"] == ["body", "name"]


def test_create_card_with_empty_name_returns_422(auth_client: TestClient) -> None:
    """氏名が空文字の場合は 422 が返ること（min_length=1 による検証）。"""
    response = auth_client.post("/cards", json={"name": ""})

    assert response.status_code == 422


def test_create_card_with_whitespace_name_returns_422(auth_client: TestClient) -> None:
    """氏名が空白だけの場合も 422 が返ること。

    str_strip_whitespace=True により前後の空白が取り除かれ、
    結果が空文字になるため min_length=1 で弾かれる。
    """
    response = auth_client.post("/cards", json={"name": "   "})

    assert response.status_code == 422


def test_create_card_with_too_long_name_returns_422(auth_client: TestClient) -> None:
    """氏名が 255 文字を超える場合は 422 が返ること。

    DB の列は String(255) なので、ここで弾かないと INSERT で失敗し、
    クライアントには原因の分からない 500 が返ってしまう。
    """
    response = auth_client.post("/cards", json={"name": "あ" * 256})

    assert response.status_code == 422

    # 255 文字ちょうどは通ること（境界値の確認）
    ok_response = auth_client.post("/cards", json={"name": "あ" * 255})
    assert ok_response.status_code == 201


def test_create_card_strips_whitespace(auth_client: TestClient) -> None:
    """前後の空白が取り除かれて保存されること。

    OCR の結果には余分な空白が混ざりやすいため、入口で整えている。
    """
    response = auth_client.post("/cards", json={"name": "  山田太郎  ", "company": " サンプル社 "})

    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "山田太郎"
    assert body["company"] == "サンプル社"


def test_openapi_contains_cards_post(auth_client: TestClient) -> None:
    """OpenAPI 仕様に POST /cards が載っていること（フロントの型生成の前提）。"""
    schema = auth_client.get("/openapi.json").json()

    assert "/cards" in schema["paths"]
    assert "post" in schema["paths"]["/cards"]
    # 201 が仕様に載っていること
    assert "201" in schema["paths"]["/cards"]["post"]["responses"]
    assert "CardCreate" in schema["components"]["schemas"]
    assert "CardRead" in schema["components"]["schemas"]


def test_create_card_rejects_naive_captured_at(auth_client: TestClient) -> None:
    """captured_at にタイムゾーンのない値を送ると 422 が返ること。

    なぜ弾くのか:
        "2026-12-08T10:30:00" は「どの地域の 10:30 か」が決まっていない。
        この値を timestamptz の列に入れると、PostgreSQL は
        DB セッションのタイムゾーン設定で解釈する。
        設定が UTC なら 10:30 UTC（= 19:30 JST）として保存され、
        「10:30 JST のつもり」から 9 時間ずれる。

        サーバーが勝手に解釈するより、送る側にタイムゾーンを
        明示させる方が事故が起きない（AwareDatetime による検証）。
    """
    response = auth_client.post(
        "/cards",
        json={"name": "山田太郎", "captured_at": "2026-12-08T10:30:00"},
    )

    assert response.status_code == 422
    detail = response.json()["detail"][0]
    assert detail["loc"] == ["body", "captured_at"]
    assert "timezone" in detail["msg"].lower()


def test_create_card_accepts_utc_captured_at(auth_client: TestClient) -> None:
    """末尾 Z（UTC）の形式も受け付けること。

    フロント（JS）の new Date().toISOString() は Z 付きを返すので、
    この形式が通ることが実運用の前提になる。
    """
    response = auth_client.post(
        "/cards",
        json={"name": "山田太郎", "captured_at": "2026-12-08T01:30:00Z"},
    )

    assert response.status_code == 201
    assert datetime.fromisoformat(response.json()["captured_at"]) == datetime.fromisoformat(
        "2026-12-08T01:30:00+00:00"
    )
