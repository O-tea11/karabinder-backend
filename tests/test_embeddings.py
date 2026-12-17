"""要約と課題のベクトルの保存のテスト（docs/specs/embeddings.md §8）。

本物の Ollama は呼ばない（SUM-21 と同じ）。CI に Ollama は無く、
変換の質は手で確かめる（EMB-23）。ここで確かめるのは、
「何を変換に回し、何を保存し、いつ消すか」という決まりごとのほう。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core import embeddings as embeddings_core
from app.core import ollama
from app.core.config import get_settings
from app.core.embeddings import EMBEDDING_DIMENSIONS, has_summary_text
from app.core.ollama import OllamaError
from app.models.conversation import Conversation
from app.models.pain_point import PainPoint

MET_AT = "2026-12-08T10:30:00+09:00"
SUMMARY = "- 在庫管理が手作業で、月末の棚卸しに 2 日かかっている\n- 来週までに見積もりを送る"


def _vector(value: float) -> list[float]:
    return [value] * EMBEDDING_DIMENSIONS


def _create_card(client: TestClient) -> int:
    card = client.post("/cards", json={"name": "山田太郎"})
    assert card.status_code == 201, card.text
    card_id: int = card.json()["id"]
    return card_id


def _create_conversation(client: TestClient, card_id: int, **extra: object) -> int:
    created = client.post(f"/cards/{card_id}/conversations", json={"met_at": MET_AT, **extra})
    assert created.status_code == 201, created.text
    conversation_id: int = created.json()["id"]
    return conversation_id


def _add_pain_points(
    db: Session, conversation_id: int, texts: list[str], *, embedding: list[float] | None = None
) -> list[int]:
    """課題を DB に直接入れ、id を position の順に返す（抽出のジョブを通さないため）。"""
    rows = [
        PainPoint(
            conversation_id=conversation_id, position=position, text=text, embedding=embedding
        )
        for position, text in enumerate(texts)
    ]
    db.add_all(rows)
    db.commit()
    return [row.id for row in rows]


@contextmanager
def collect_sql() -> Iterator[list[str]]:
    """この中で実行された SQL を集める（test_pain_points.py の count_selects と同じ仕組み）。"""
    statements: list[str] = []

    def before_cursor_execute(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(Engine, "before_cursor_execute", before_cursor_execute)


# ======================================================== 変換の呼び出し（EMB-03・EMB-04）


@pytest.mark.parametrize(
    ("summary", "expected"),
    [(None, False), ("", False), ("  \n", False), ("- 在庫管理が手作業", True)],
)
def test_has_summary_text(summary: str | None, expected: bool) -> None:
    """要約が NULL・空白だけなら「要約が無い」と扱うこと（EMB-06）。"""
    assert has_summary_text(summary) is expected


def test_embed_texts_rejects_wrong_dimensions(monkeypatch: pytest.MonkeyPatch) -> None:
    """次元数が違うベクトルが返ったら、保存させずに失敗させること（EMB-04、T-08）。

    EMBEDDING_MODEL を次元数の違うモデルに変えたときに、
    列に入らない値や、別の空間のベクトルが混ざるのを防ぐ。
    """
    monkeypatch.setattr(embeddings_core.ollama, "embed", lambda texts, settings: [[0.1] * 512])

    with pytest.raises(OllamaError, match="次元数"):
        embeddings_core.embed_texts(["在庫管理が手作業"])


def test_embed_texts_returns_vectors_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """渡した順にベクトルを返すこと（呼ぶ側は順番で要約と課題を対応させる）。"""
    vectors = [[0.0] * EMBEDDING_DIMENSIONS, [1.0] * EMBEDDING_DIMENSIONS]
    monkeypatch.setattr(embeddings_core.ollama, "embed", lambda texts, settings: vectors)

    assert embeddings_core.embed_texts(["a", "b"]) == vectors


def test_embed_reports_an_unreachable_ollama() -> None:
    """Ollama に繋がらないとき、httpx の例外ではなく OllamaError になること（EMB-17）。"""
    broken = get_settings().model_copy(update={"ollama_url": "http://127.0.0.1:9"})

    with pytest.raises(OllamaError):
        ollama.embed(["在庫管理が手作業"], broken)


def test_embed_rejects_a_short_response(monkeypatch: pytest.MonkeyPatch) -> None:
    """入力より少ない数のベクトルが返ったら失敗させること。

    数が合わないまま順番で対応させると、課題に別の課題のベクトルが入る。
    """

    def short_response(*args: Any, **kwargs: Any) -> httpx.Response:
        return httpx.Response(
            200,
            json={"embeddings": [[0.0] * EMBEDDING_DIMENSIONS]},
            request=httpx.Request("POST", "http://ollama.test/api/embed"),
        )

    monkeypatch.setattr(ollama.httpx, "post", short_response)

    with pytest.raises(OllamaError):
        ollama.embed(["a", "b"], get_settings())


# ======================================================== 列（EMB-05・EMB-07・EMB-22）


def test_vectors_round_trip(auth_client: TestClient, db_session: Session) -> None:
    """要約と課題のベクトルを保存して、読み直せること（EMB-05・EMB-07）。"""
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)
    conversation = db_session.get(Conversation, conversation_id)
    assert conversation is not None
    conversation.summary_embedding = _vector(0.5)
    db_session.commit()
    _add_pain_points(db_session, conversation_id, ["在庫管理が手作業"], embedding=_vector(0.25))
    db_session.expire_all()

    reloaded = db_session.get(Conversation, conversation_id)
    assert reloaded is not None
    assert reloaded.summary_embedding is not None
    assert len(reloaded.summary_embedding) == EMBEDDING_DIMENSIONS
    assert reloaded.pain_points[0].embedding is not None
    assert float(reloaded.pain_points[0].embedding[0]) == 0.25


def test_card_detail_does_not_load_vectors(auth_client: TestClient, db_session: Session) -> None:
    """名刺の詳細を返すときに、ベクトルの列を読まないこと（列を deferred にする理由）。

    課題は会話記録と一緒に読む（PAIN-22）ので、ベクトルも読む設定だと、
    名刺の詳細のたびに「課題の数 × 1,024 個の数」を DB から運ぶことになる。
    API はベクトルを返さない（EMB-22）ので、読むだけ無駄になる。
    """
    card_id = _create_card(auth_client)
    conversation_id = _create_conversation(auth_client, card_id, summary=SUMMARY)
    _add_pain_points(db_session, conversation_id, ["在庫管理が手作業"], embedding=_vector(0.5))
    db_session.expire_all()

    with collect_sql() as statements:
        detail = auth_client.get(f"/cards/{card_id}")
        listing = auth_client.get(f"/cards/{card_id}/conversations")

    assert detail.status_code == 200, detail.text
    assert listing.status_code == 200, listing.text
    assert [s for s in statements if "embedding" in s] == []


def test_api_does_not_return_vectors(auth_client: TestClient, db_session: Session) -> None:
    """会話記録の API の応答にベクトルが入らないこと（EMB-22、T-18）。"""
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)
    conversation = db_session.get(Conversation, conversation_id)
    assert conversation is not None
    conversation.summary_embedding = _vector(0.5)
    db_session.commit()
    _add_pain_points(db_session, conversation_id, ["在庫管理が手作業"], embedding=_vector(0.5))

    response = auth_client.get(f"/conversations/{conversation_id}")

    assert response.status_code == 200, response.text
    assert "embedding" not in response.text
