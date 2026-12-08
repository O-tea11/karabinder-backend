"""名刺画像のアップロードと取得のテスト。

仕様書 docs/specs/card-image.md §7 の受け入れ条件（T-01〜T-13）に対応する。

本物の RustFS に接続する（docker compose up -d が必要）。
画像はテスト用のバケット（karabinder-test）に置き、前後で cards/ 以下を消す（image_storage）。

テストの画像について:
    実在の名刺画像はリポジトリに入れない（個人情報のため）。
    API は先頭のバイト列（マジックナンバー）で種類を判定するだけなので、
    「正しい先頭 + ダミーのバイト列」をテストの中で作って送る。
"""

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy.orm import Session

from app.api.deps import get_storage_settings
from app.core.config import Settings
from app.core.storage import ObjectNotFoundError, get_object
from app.models.card import Card
from tests.auth_helpers import LoggedInUser, log_in_new_user

# 先頭のバイト列だけが本物で、後ろはダミー（docs/specs/card-image.md §4.2）
JPEG = b"\xff\xd8\xff\xe0" + b"dummy-jpeg-body"
PNG = b"\x89PNG\r\n\x1a\n" + b"dummy-png-body"
HEIC = b"\x00\x00\x00\x18ftypheic" + b"\x00\x00\x00\x00mif1heic" + b"dummy-heic-body"
HEIF = b"\x00\x00\x00\x18ftypmif1" + b"\x00\x00\x00\x00mif1heic" + b"dummy-heif-body"

MAX_BYTES = 10 * 1024 * 1024

pytestmark = pytest.mark.usefixtures("image_storage")


def _create_card(client: TestClient, headers: dict[str, str] | None = None) -> int:
    response = client.post("/cards", json={"name": "山田太郎"}, headers=headers)
    assert response.status_code == 201, response.text
    card_id: int = response.json()["id"]
    return card_id


def _upload(
    client: TestClient,
    card_id: int,
    data: bytes,
    *,
    content_type: str = "application/octet-stream",
    headers: dict[str, str] | None = None,
) -> Response:
    # files= で送ると multipart/form-data になる。content_type はわざとあいまいにして、
    # API がリクエストの Content-Type ではなく中身で判定していることを確かめる
    return client.post(
        f"/cards/{card_id}/image",
        files={"file": ("card", data, content_type)},
        headers=headers,
    )


def _key(card_id: int) -> str:
    return f"cards/{card_id}/image"


# ================================================================ アップロード（T-01）


@pytest.mark.parametrize(
    ("data", "expected_type"),
    [(JPEG, "image/jpeg"), (PNG, "image/png"), (HEIC, "image/heic"), (HEIF, "image/heif")],
)
def test_upload_saves_image(
    auth_client: TestClient, image_storage: Settings, data: bytes, expected_type: str
) -> None:
    card_id = _create_card(auth_client)

    response = _upload(auth_client, card_id, data)

    assert response.status_code == 200, response.text
    assert response.json()["id"] == card_id
    assert response.json()["image_url"] == f"/cards/{card_id}/image"
    stored = get_object(_key(card_id), settings=image_storage)
    assert stored.data == data
    assert stored.content_type == expected_type


# ================================================================ 取得（T-02、T-08）


def test_get_image_returns_bytes_and_headers(auth_client: TestClient) -> None:
    card_id = _create_card(auth_client)
    _upload(auth_client, card_id, PNG)

    response = auth_client.get(f"/cards/{card_id}/image")

    assert response.status_code == 200
    assert response.content == PNG
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "private, no-cache"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_get_image_of_card_without_image_is_404(auth_client: TestClient) -> None:
    card_id = _create_card(auth_client)

    response = auth_client.get(f"/cards/{card_id}/image")

    assert response.status_code == 404
    assert response.json() == {"detail": "名刺の画像がありません"}


def test_get_image_missing_in_storage_is_404(auth_client: TestClient, db_session: Session) -> None:
    """IMG-13: image_key があるのにストレージに無い場合も、画像が無いのと同じ 404。"""
    card_id = _create_card(auth_client)
    card = db_session.get(Card, card_id)
    assert card is not None
    card.image_key = _key(card_id)
    db_session.flush()

    response = auth_client.get(f"/cards/{card_id}/image")

    assert response.status_code == 404
    assert response.json() == {"detail": "名刺の画像がありません"}


# ================================================================ 撮り直し（T-03）


def test_reupload_replaces_image(auth_client: TestClient, image_storage: Settings) -> None:
    card_id = _create_card(auth_client)
    _upload(auth_client, card_id, JPEG)

    response = _upload(auth_client, card_id, PNG)

    assert response.status_code == 200
    fetched = auth_client.get(f"/cards/{card_id}/image")
    assert fetched.content == PNG
    assert fetched.headers["content-type"] == "image/png"
    stored = get_object(_key(card_id), settings=image_storage)
    assert stored.data == PNG


# ================================================================ 大きさの上限（T-04）


def test_upload_accepts_exactly_the_limit(auth_client: TestClient) -> None:
    card_id = _create_card(auth_client)
    data = JPEG + b"\x00" * (MAX_BYTES - len(JPEG))
    assert len(data) == MAX_BYTES

    response = _upload(auth_client, card_id, data)

    assert response.status_code == 200


def test_upload_rejects_over_the_limit(auth_client: TestClient, image_storage: Settings) -> None:
    card_id = _create_card(auth_client)
    data = JPEG + b"\x00" * (MAX_BYTES - len(JPEG) + 1)

    response = _upload(auth_client, card_id, data)

    assert response.status_code == 413
    assert response.json() == {"detail": "画像が大きすぎます（上限 10 MB）"}
    # 検証に失敗したら、ストレージにも DB にも何も書かない（IMG-10）
    assert auth_client.get(f"/cards/{card_id}").json()["image_url"] is None
    with pytest.raises(ObjectNotFoundError):
        get_object(_key(card_id), settings=image_storage)


# ================================================================ 画像以外（T-05）


@pytest.mark.parametrize(
    "data",
    [
        b"just some text",
        b"%PDF-1.7\n%dummy",
        b"GIF89a" + b"dummy-gif",
        # ftyp はあるが、HEIC・HEIF ではないブランド（MP4 の動画）
        b"\x00\x00\x00\x18ftypisom" + b"dummy-mp4",
        # 先頭だけ JPEG に似ているが足りない
        b"\xff\xd8",
    ],
)
def test_upload_rejects_non_images(auth_client: TestClient, data: bytes) -> None:
    card_id = _create_card(auth_client)

    response = _upload(auth_client, card_id, data)

    assert response.status_code == 415
    assert response.json() == {"detail": "JPEG・PNG・HEIC の画像だけを受け付けます"}


def test_upload_ignores_request_content_type(auth_client: TestClient) -> None:
    """リクエストの Content-Type を image/jpeg と偽っても、中身がテキストなら 415。"""
    card_id = _create_card(auth_client)

    response = _upload(auth_client, card_id, b"not an image", content_type="image/jpeg")

    assert response.status_code == 415


# ================================================================ 空・ファイル無し（T-06）


def test_upload_rejects_empty_file(auth_client: TestClient) -> None:
    card_id = _create_card(auth_client)

    response = _upload(auth_client, card_id, b"")

    assert response.status_code == 422
    assert response.json() == {"detail": "画像が空です"}


def test_upload_requires_file(auth_client: TestClient) -> None:
    card_id = _create_card(auth_client)

    response = auth_client.post(f"/cards/{card_id}/image")

    assert response.status_code == 422


# ================================================================ 他人の名刺（T-07）


def test_cannot_upload_or_get_other_users_card_image(
    auth_client: TestClient, client: TestClient, image_storage: Settings
) -> None:
    other: LoggedInUser = log_in_new_user(client, "other@example.com")
    theirs = _create_card(auth_client, headers=other.headers)
    _upload(auth_client, theirs, JPEG, headers=other.headers)
    missing = theirs + 1000

    upload_others = _upload(auth_client, theirs, PNG)
    upload_missing = _upload(auth_client, missing, PNG)
    get_others = auth_client.get(f"/cards/{theirs}/image")
    get_missing = auth_client.get(f"/cards/{missing}/image")

    for response in (upload_others, upload_missing, get_others, get_missing):
        assert response.status_code == 404
    assert (
        upload_others.json()
        == get_others.json()
        == {"detail": f"名刺が見つかりません (id={theirs})"}
    )
    # 他人の画像は書き換わっていない
    assert get_object(_key(theirs), settings=image_storage).data == JPEG


# ================================================================ 未ログイン（T-09）


def test_image_endpoints_require_login(client: TestClient) -> None:
    upload = _upload(client, 1, JPEG)
    fetched = client.get("/cards/1/image")

    assert upload.status_code == fetched.status_code == 401


# ================================================================ 名刺の削除（T-10）


def test_deleting_card_deletes_image(auth_client: TestClient, image_storage: Settings) -> None:
    card_id = _create_card(auth_client)
    _upload(auth_client, card_id, JPEG)

    response = auth_client.delete(f"/cards/{card_id}")

    assert response.status_code == 204
    with pytest.raises(ObjectNotFoundError):
        get_object(_key(card_id), settings=image_storage)


# ================================================================ ストレージの障害（T-11）


@pytest.fixture
def unreachable_storage(auth_client: TestClient) -> None:
    """画像の API が使うストレージを、つながらない接続先に差し替える。"""
    unreachable = Settings(  # type: ignore[call-arg]
        _env_file=None, storage_endpoint_url="http://127.0.0.1:9"
    )
    app = auth_client.app
    assert hasattr(app, "dependency_overrides")
    app.dependency_overrides[get_storage_settings] = lambda: unreachable


def _card_with_image_key(auth_client: TestClient, db_session: Session) -> int:
    card_id = _create_card(auth_client)
    card = db_session.get(Card, card_id)
    assert card is not None
    card.image_key = _key(card_id)
    db_session.flush()
    return card_id


@pytest.mark.usefixtures("unreachable_storage")
def test_upload_when_storage_is_down_returns_503(
    auth_client: TestClient, db_session: Session
) -> None:
    card_id = _create_card(auth_client)

    response = _upload(auth_client, card_id, JPEG)

    assert response.status_code == 503
    assert response.json() == {"detail": "画像の保存先に接続できません"}
    db_session.expire_all()
    card = db_session.get(Card, card_id)
    assert card is not None
    assert card.image_key is None


@pytest.mark.usefixtures("unreachable_storage")
def test_get_image_when_storage_is_down_returns_503(
    auth_client: TestClient, db_session: Session
) -> None:
    card_id = _card_with_image_key(auth_client, db_session)

    response = auth_client.get(f"/cards/{card_id}/image")

    assert response.status_code == 503
    assert response.json() == {"detail": "画像の保存先に接続できません"}


@pytest.mark.usefixtures("unreachable_storage")
def test_delete_card_with_image_when_storage_is_down_returns_503(
    auth_client: TestClient, db_session: Session
) -> None:
    """IMG-06: 画像を消せないときは名刺も消さない（画像だけが残るのを防ぐ）。"""
    card_id = _card_with_image_key(auth_client, db_session)

    response = auth_client.delete(f"/cards/{card_id}")

    assert response.status_code == 503
    db_session.expire_all()
    assert db_session.get(Card, card_id) is not None


@pytest.mark.usefixtures("unreachable_storage")
def test_delete_card_without_image_does_not_need_storage(auth_client: TestClient) -> None:
    """画像の無い名刺は、ストレージにつながらなくても削除できる。"""
    card_id = _create_card(auth_client)

    response = auth_client.delete(f"/cards/{card_id}")

    assert response.status_code == 204


# ================================================================ image_url は入力にしない（T-12）


def test_image_url_in_body_is_ignored(auth_client: TestClient, db_session: Session) -> None:
    created = auth_client.post("/cards", json={"name": "山田太郎", "image_url": "cards/999/image"})
    card_id = created.json()["id"]
    updated = auth_client.patch(f"/cards/{card_id}", json={"image_url": "cards/999/image"})

    assert created.status_code == 201
    assert updated.status_code == 200
    assert created.json()["image_url"] is None
    assert updated.json()["image_url"] is None
    db_session.expire_all()
    card = db_session.get(Card, card_id)
    assert card is not None
    assert card.image_key is None


# ================================================================ OpenAPI（T-13）


@pytest.mark.parametrize("method", ["post", "get"])
def test_openapi_contains_image_endpoints(client: TestClient, method: str) -> None:
    schema = client.get("/openapi.json").json()

    operation = schema["paths"]["/cards/{card_id}/image"][method]
    assert operation["security"] == [{"OAuth2PasswordBearer": []}]


def test_openapi_card_read_exposes_url_not_key(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()

    properties = schema["components"]["schemas"]["CardRead"]["properties"]
    assert "image_url" in properties
    assert "image_key" not in properties
    create_properties = schema["components"]["schemas"]["CardCreate"]["properties"]
    assert "image_url" not in create_properties
