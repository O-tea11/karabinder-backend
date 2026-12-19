"""話した内容での名刺の意味検索のテスト（docs/specs/search.md §6）。

本物の Ollama は呼ばない。検索語の変換を、決まった向きのベクトルを返すものに差し替え、
要約・課題のベクトルもテストで直接入れる。

向きの作り方:
    1 番目と 2 番目の成分だけを使い、検索語のベクトルを (1, 0, 0, ...) にする。
    要約・課題のベクトルを (s, √(1 - s²), 0, ...) にすると、検索語とのコサイン類似度が
    ちょうど s になる（どちらも長さ 1 なので、内積がそのまま類似度）。
    これで「どれがどれだけ近いか」をテストの側で決められる。
"""

import math
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.api.routes import search as search_route
from app.core import embeddings as embeddings_core
from app.core import ollama
from app.core.config import Settings, get_settings
from app.core.embeddings import EMBEDDING_DIMENSIONS
from app.core.ollama import OllamaError
from app.models.conversation import Conversation
from app.models.pain_point import PainPoint
from tests.auth_helpers import LoggedInUser, log_in_new_user

MET_AT = "2026-12-08T10:30:00+09:00"
QUERY = "在庫管理に困っている人"


def _toward(similarity: float) -> list[float]:
    """検索語とのコサイン類似度が similarity になる、長さ 1 のベクトル。"""
    vector = [0.0] * EMBEDDING_DIMENSIONS
    vector[0] = similarity
    vector[1] = math.sqrt(1 - similarity**2)
    return vector


QUERY_VECTOR = _toward(1.0)


@pytest.fixture(autouse=True)
def fake_query_embedding(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """検索語の変換を差し替える。渡された検索語を記録する。"""
    received: list[list[str]] = []

    def embed(
        texts: list[str],
        *,
        settings: Settings | None = None,
        timeout_seconds: float | None = None,
    ) -> list[list[float]]:
        received.append(list(texts))
        return [QUERY_VECTOR for _ in texts]

    monkeypatch.setattr(search_route, "embed_texts", embed)
    return received


def _create_card(client: TestClient, name: str = "山田太郎", **headers: Any) -> int:
    card = client.post("/cards", json={"name": name}, **headers)
    assert card.status_code == 201, card.text
    card_id: int = card.json()["id"]
    return card_id


def _create_conversation(
    client: TestClient, card_id: int, summary: str | None = None, **headers: Any
) -> int:
    body: dict[str, object] = {"met_at": MET_AT}
    if summary is not None:
        body["summary"] = summary
    created = client.post(f"/cards/{card_id}/conversations", json=body, **headers)
    assert created.status_code == 201, created.text
    conversation_id: int = created.json()["id"]
    return conversation_id


def _set_summary_vector(db: Session, conversation_id: int, similarity: float | None) -> None:
    conversation = db.get(Conversation, conversation_id)
    assert conversation is not None
    conversation.summary_embedding = None if similarity is None else _toward(similarity)
    db.commit()


def _add_pain_point(
    db: Session, conversation_id: int, text: str, similarity: float | None, position: int = 0
) -> None:
    db.add(
        PainPoint(
            conversation_id=conversation_id,
            position=position,
            text=text,
            embedding=None if similarity is None else _toward(similarity),
        )
    )
    db.commit()


def _search(client: TestClient, **params: Any) -> list[dict[str, Any]]:
    response = client.get("/search", params={"q": QUERY, **params})
    assert response.status_code == 200, response.text
    results: list[dict[str, Any]] = response.json()
    return results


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


# ================================================================ 比べ方と並び順


def test_search_returns_cards_in_order_of_similarity(
    auth_client: TestClient, db_session: Session, fake_query_embedding: list[list[str]]
) -> None:
    """近い順に名刺が返り、近さといちばん近かったものが入ること（SRCH-07・08・10、T-01）。"""
    far = _create_card(auth_client, "遠い人")
    near = _create_card(auth_client, "近い人")
    far_conversation = _create_conversation(auth_client, far, summary="- 採用の話")
    near_conversation = _create_conversation(auth_client, near, summary="- 在庫の話")
    _set_summary_vector(db_session, far_conversation, 0.6)
    _set_summary_vector(db_session, near_conversation, 0.9)

    # 前後に全角・半角の空白を付けて送る（変換に回す前に除くことを確かめるため）
    results = _search(auth_client, q=f"\u3000{QUERY} ")

    assert [r["card"]["name"] for r in results] == ["近い人", "遠い人"]
    assert results[0]["similarity"] == pytest.approx(0.9, abs=1e-4)
    assert results[0]["match"] == {
        "kind": "summary",
        "text": "- 在庫の話",
        "conversation_id": near_conversation,
    }
    # 名刺は GET /cards の 1 件と同じ形（タグ・最後に会った日時も入る）
    assert {"id", "name", "tags", "last_met_at"} <= results[0]["card"].keys()
    # 検索語は前後の空白を除いてから変換に回す
    assert fake_query_embedding == [[QUERY]]


def test_search_picks_the_best_match_per_card(auth_client: TestClient, db_session: Session) -> None:
    """要約と課題の両方と比べ、名刺ごとにいちばん近いものを選ぶこと（SRCH-06・08、T-02）。

    1 枚の名刺に会話記録が 2 件・課題が 2 件あっても、結果に出るのは 1 回だけ。
    """
    card_id = _create_card(auth_client)
    first = _create_conversation(auth_client, card_id, summary="- 1 回目の要約")
    second = _create_conversation(auth_client, card_id, summary="- 2 回目の要約")
    _set_summary_vector(db_session, first, 0.7)
    _set_summary_vector(db_session, second, 0.6)
    _add_pain_point(db_session, second, "在庫管理が手作業", 0.95)
    _add_pain_point(db_session, second, "採用が進まない", 0.56, position=1)

    results = _search(auth_client)

    assert len(results) == 1
    assert results[0]["similarity"] == pytest.approx(0.95, abs=1e-4)
    assert results[0]["match"] == {
        "kind": "pain_point",
        "text": "在庫管理が手作業",
        "conversation_id": second,
    }


def test_search_prefers_pain_point_on_a_tie(auth_client: TestClient, db_session: Session) -> None:
    """同じ近さなら、課題を要約より先に選ぶこと（SRCH-08、T-12）。

    課題の方が短く、「なぜこの人が出てきたか」がひと目で分かるため。
    """
    card_id = _create_card(auth_client)
    conversation_id = _create_conversation(auth_client, card_id, summary="- 要約")
    _set_summary_vector(db_session, conversation_id, 0.8)
    _add_pain_point(db_session, conversation_id, "在庫管理が手作業", 0.8)

    results = _search(auth_client)

    assert results[0]["match"]["kind"] == "pain_point"


def test_search_drops_cards_below_the_threshold(
    auth_client: TestClient, db_session: Session
) -> None:
    """しきい値（既定 0.55）未満の名刺は返さず、設定で変えられること（SRCH-09、T-03）。"""
    above = _create_card(auth_client, "しきい値より上")
    below = _create_card(auth_client, "しきい値より下")
    _set_summary_vector(db_session, _create_conversation(auth_client, above, summary="- a"), 0.56)
    _set_summary_vector(db_session, _create_conversation(auth_client, below, summary="- b"), 0.54)

    assert [r["card"]["name"] for r in _search(auth_client)] == ["しきい値より上"]

    loose = get_settings().model_copy(update={"search_min_similarity": 0.5})
    app: Any = auth_client.app
    app.dependency_overrides[get_settings] = lambda: loose
    assert [r["card"]["name"] for r in _search(auth_client)] == ["しきい値より上", "しきい値より下"]


def test_search_ignores_other_users_cards(
    client: TestClient,
    auth_client: TestClient,
    db_session: Session,
    logged_in_user: LoggedInUser,
) -> None:
    """他のユーザーの名刺は、どれほど近くても返さないこと（SRCH-03、T-04）。"""
    mine = _create_card(auth_client, "自分の名刺")
    _set_summary_vector(db_session, _create_conversation(auth_client, mine, summary="- a"), 0.6)
    other = log_in_new_user(client, "other@example.com")
    theirs = _create_card(client, "他人の名刺", headers=other.headers)
    their_conversation = _create_conversation(client, theirs, summary="- b", headers=other.headers)
    _set_summary_vector(db_session, their_conversation, 0.99)
    # 課題の側も、要約とは別の結合（課題 → 会話記録 → 名刺）で絞っているので、別に確かめる
    _add_pain_point(db_session, their_conversation, "他人の課題", 0.99)

    results = client.get(
        "/search",
        params={"q": QUERY},
        headers={"Authorization": auth_client.headers["Authorization"]},
    )

    assert results.status_code == 200, results.text
    assert [r["card"]["name"] for r in results.json()] == ["自分の名刺"]


def test_search_skips_missing_vectors(auth_client: TestClient, db_session: Session) -> None:
    """ベクトルがまだ無い要約・課題は比べず、エラーにもしないこと（SRCH-06、T-05）。"""
    card_id = _create_card(auth_client)
    conversation_id = _create_conversation(auth_client, card_id, summary="- まだベクトルが無い")
    _add_pain_point(db_session, conversation_id, "在庫管理が手作業", None)

    assert _search(auth_client) == []


def test_search_limits_and_breaks_ties_by_card_id(
    auth_client: TestClient, db_session: Session
) -> None:
    """limit 件で切れ、同じ近さなら名刺の ID の順に並ぶこと（SRCH-10、T-06）。"""
    card_ids = [_create_card(auth_client, f"名刺{i}") for i in range(3)]
    for card_id in card_ids:
        conversation_id = _create_conversation(auth_client, card_id, summary="- 同じ近さ")
        _set_summary_vector(db_session, conversation_id, 0.7)

    results = _search(auth_client, limit=2)

    assert [r["card"]["id"] for r in results] == card_ids[:2]


# ================================================================ 入力とエラー


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"q": ""},
        {"q": "   "},
        {"q": "あ" * 201},
        {"q": QUERY, "limit": 0},
        {"q": QUERY, "limit": 51},
    ],
)
def test_search_rejects_invalid_input(auth_client: TestClient, params: dict[str, Any]) -> None:
    """q が無い・空白だけ・長すぎる、limit が範囲外なら 422 を返すこと（SRCH-04、T-07）。"""
    response = auth_client.get("/search", params=params)

    assert response.status_code == 422, response.text


def test_search_reports_an_unreachable_ollama(
    auth_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """検索語を変換できないときは 503 を返すこと（SRCH-05、T-08）。

    500 にすると「サーバーの不具合」に見える。Ollama が動き出せば直るので、
    「時間をおいて送り直す」ことを伝える。
    """

    def unreachable(texts: list[str], **kwargs: Any) -> list[list[float]]:
        raise OllamaError("Ollama に接続できません")

    monkeypatch.setattr(search_route, "embed_texts", unreachable)

    response = auth_client.get("/search", params={"q": QUERY})

    assert response.status_code == 503
    assert response.json() == {
        "detail": "意味検索を行えませんでした（時間をおいて送り直してください）"
    }


def test_search_requires_login(client: TestClient) -> None:
    """認証が無ければ 401 を返すこと（SRCH-03、T-09）。"""
    assert client.get("/search", params={"q": QUERY}).status_code == 401


# ================================================================ 性能と出力


def test_search_query_count_does_not_grow_with_cards(
    auth_client: TestClient, db_session: Session
) -> None:
    """名刺が何枚でも、問い合わせの回数が変わらないこと（SRCH-12、T-10）。"""

    def count_for(cards: int) -> int:
        for i in range(cards):
            card_id = _create_card(auth_client, f"名刺{cards}-{i}")
            conversation_id = _create_conversation(auth_client, card_id, summary="- 要約")
            _set_summary_vector(db_session, conversation_id, 0.7)
            _add_pain_point(db_session, conversation_id, "在庫管理が手作業", 0.8)
        db_session.expire_all()
        with count_selects() as statements:
            _search(auth_client)
        return len(statements)

    assert count_for(1) == count_for(3)


def test_search_does_not_return_vectors(auth_client: TestClient, db_session: Session) -> None:
    """レスポンスにベクトルが入らないこと（SRCH-11、T-11）。"""
    card_id = _create_card(auth_client)
    conversation_id = _create_conversation(auth_client, card_id, summary="- 要約")
    _set_summary_vector(db_session, conversation_id, 0.7)

    response = auth_client.get("/search", params={"q": QUERY})

    assert response.status_code == 200, response.text
    assert "embedding" not in response.text


def test_search_uses_a_short_timeout_for_ollama(
    auth_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """検索語の変換には、ジョブより短い時間の上限を使うこと（SRCH-14）。

    ジョブ向けの上限（600 秒）のままだと、Ollama が要約の生成で塞がっているときに、
    検索のリクエストが DB の接続を抱えたまま 10 分待つ。同時に何件か来ると接続が尽き、
    検索と関係の無い API まで止まる。
    """
    monkeypatch.setattr(search_route, "embed_texts", embeddings_core.embed_texts)
    seen: list[object] = []

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        seen.append(kwargs.get("timeout"))
        return httpx.Response(
            200,
            json={"embeddings": [QUERY_VECTOR]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(ollama.httpx, "post", fake_post)

    response = auth_client.get("/search", params={"q": QUERY})

    assert response.status_code == 200, response.text
    assert seen == [get_settings().search_request_timeout_seconds]
    assert (
        get_settings().search_request_timeout_seconds
        < get_settings().summary_request_timeout_seconds
    )


def test_search_accepts_200_characters_after_stripping(auth_client: TestClient) -> None:
    """前後の空白を除いてから長さを確かめること（SRCH-04）。"""
    response = auth_client.get("/search", params={"q": " " + "あ" * 200 + " "})

    assert response.status_code == 200, response.text
