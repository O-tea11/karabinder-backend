"""要約と課題のベクトルの保存のテスト（docs/specs/embeddings.md §8）。

本物の Ollama は呼ばない（SUM-21 と同じ）。CI に Ollama は無く、
変換の質は手で確かめる（EMB-23）。ここで確かめるのは、
「何を変換に回し、何を保存し、いつ消すか」という決まりごとのほう。
"""

from typing import Any

import httpx
import pytest

from app.core import embeddings as embeddings_core
from app.core import ollama
from app.core.config import get_settings
from app.core.embeddings import EMBEDDING_DIMENSIONS, has_summary_text
from app.core.ollama import OllamaError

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
