"""要約と課題のベクトルの保存のテスト（docs/specs/embeddings.md §8）。

本物の Ollama は呼ばない（SUM-21 と同じ）。CI に Ollama は無く、
変換の質は手で確かめる（EMB-23）。ここで確かめるのは、
「何を変換に回し、何を保存し、いつ消すか」という決まりごとのほう。
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from redis.exceptions import RedisError
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.api.deps import get_job_queue
from app.core import embeddings as embeddings_core
from app.core import ollama
from app.core.config import Settings, get_settings
from app.core.embeddings import EMBEDDING_DIMENSIONS, has_summary_text
from app.core.ollama import OllamaError
from app.models.conversation import Conversation
from app.models.pain_point import PainPoint
from app.workers.queue import get_queue
from app.workers.tasks import embeddings as embeddings_task
from app.workers.tasks import pain_points as pain_points_task
from tests.auth_helpers import LoggedInUser, log_in_new_user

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
    monkeypatch.setattr(
        embeddings_core.ollama, "embed", lambda texts, settings, **kwargs: [[0.1] * 512]
    )

    with pytest.raises(OllamaError, match="次元数"):
        embeddings_core.embed_texts(["在庫管理が手作業"])


def test_embed_texts_returns_vectors_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """渡した順にベクトルを返すこと（呼ぶ側は順番で要約と課題を対応させる）。"""
    vectors = [[0.0] * EMBEDDING_DIMENSIONS, [1.0] * EMBEDDING_DIMENSIONS]
    monkeypatch.setattr(embeddings_core.ollama, "embed", lambda texts, settings, **kwargs: vectors)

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
    # 読み出しも list[float]（numpy の配列ではない）。docs/22-embeddings.md §3 の説明の根拠
    assert isinstance(reloaded.summary_embedding, list)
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


# ======================================================== ジョブ（EMB-14〜EMB-18）


@pytest.fixture
def worker_session(
    db_session: Session, job_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ジョブが開く DB セッションを、テストのセッションに差し替える。

    設定もテスト用の Redis（DB 15）に向ける。課題のベクトルを保存したジョブは
    グループの作り直しを積む（docs/specs/clusters.md CLU-11）ので、
    差し替えないと開発用の Redis にジョブが積まれる。

    理由は tests/test_pain_points.py の同名のフィクスチャと同じ
    （worker は SessionLocal で自分でセッションを開くので、
    コミットしていないテストのデータが見えない）。
    """

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(embeddings_task, "SessionLocal", session_factory)
    monkeypatch.setattr(embeddings_task, "get_settings", lambda: job_settings)


class FakeEmbedder:
    """ベクトルへの変換を、決まった値を返すものに差し替える（SUM-21 と同じ考え方）。

    calls には渡された文章の列を呼ばれた順に記録する。
    i 番目の文章には、すべての成分が (i + 1) / 10 のベクトルを返す
    （どの文章のベクトルがどこに保存されたかを、値で見分けるため）。
    before_return を渡すと、返す直前に呼ぶ（変換の間に要約・課題が変わる場面を作るため）。
    """

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.before_return: Callable[[], None] | None = None

    def __call__(self, texts: list[str], *, settings: Settings | None = None) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.before_return is not None:
            self.before_return()
        return [_vector((index + 1) / 10) for index in range(len(texts))]


@pytest.fixture
def fake_embedder(monkeypatch: pytest.MonkeyPatch) -> FakeEmbedder:
    """差し替える先をジョブのモジュールの名前にする理由は tests/test_summary.py と同じ。"""
    fake = FakeEmbedder()
    monkeypatch.setattr(embeddings_task, "embed_texts", fake)
    return fake


def _reload(db: Session, conversation_id: int) -> Conversation:
    """DB から読み直した会話記録（ジョブが書いた値を確かめるため）。"""
    db.expire_all()
    conversation = db.get(Conversation, conversation_id)
    assert conversation is not None
    return conversation


def _first(vector: Any) -> float:
    """ベクトルの先頭の成分。"""
    return float(vector[0])


def test_job_saves_summary_and_pain_point_vectors(
    auth_client: TestClient,
    db_session: Session,
    worker_session: None,
    fake_embedder: FakeEmbedder,
) -> None:
    """要約と課題をまとめて 1 回で変換し、それぞれに保存すること（EMB-14、T-01）。"""
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)
    _add_pain_points(db_session, conversation_id, ["在庫管理が手作業", "採用が進まない"])

    result = embeddings_task.embed_conversation(conversation_id)

    assert fake_embedder.calls == [[SUMMARY, "在庫管理が手作業", "採用が進まない"]]
    conversation = _reload(db_session, conversation_id)
    assert _first(conversation.summary_embedding) == pytest.approx(0.1)
    assert [_first(p.embedding) for p in conversation.pain_points] == pytest.approx([0.2, 0.3])
    assert result == "要約 1 件・課題 2 件"


def test_job_skips_existing_vectors(
    auth_client: TestClient,
    db_session: Session,
    worker_session: None,
    fake_embedder: FakeEmbedder,
) -> None:
    """作り済みは作り直さず、作るものが無ければ Ollama を呼ばないこと（EMB-05・EMB-14、T-02）。"""
    done_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)
    done = db_session.get(Conversation, done_id)
    assert done is not None
    done.summary_embedding = _vector(0.9)
    db_session.commit()
    _add_pain_points(db_session, done_id, ["在庫管理が手作業"], embedding=_vector(0.9))
    db_session.expire_all()

    assert embeddings_task.embed_conversation(done_id) == "要約 0 件・課題 0 件"
    assert fake_embedder.calls == []

    # 要約だけ作り済み → 課題だけを変換に回す
    _add_pain_points_after(db_session, done_id, ["採用が進まない"])
    db_session.expire_all()

    assert embeddings_task.embed_conversation(done_id) == "要約 0 件・課題 1 件"
    assert fake_embedder.calls == [["採用が進まない"]]
    conversation = _reload(db_session, done_id)
    assert _first(conversation.summary_embedding) == pytest.approx(0.9)


def _add_pain_points_after(db: Session, conversation_id: int, texts: list[str]) -> None:
    """すでにある課題の後ろに、ベクトルの無い課題を足す（position が重ならないように）。"""
    start = len(db.query(PainPoint).filter_by(conversation_id=conversation_id).all())
    db.add_all(
        PainPoint(conversation_id=conversation_id, position=start + offset, text=text)
        for offset, text in enumerate(texts)
    )
    db.commit()


def test_job_skips_blank_summary(
    auth_client: TestClient,
    db_session: Session,
    worker_session: None,
    fake_embedder: FakeEmbedder,
) -> None:
    """要約が空白だけなら要約のベクトルは作らず、課題のベクトルは作ること（EMB-06、T-03）。"""
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary="  \n")
    _add_pain_points(db_session, conversation_id, ["在庫管理が手作業"])

    result = embeddings_task.embed_conversation(conversation_id)

    assert fake_embedder.calls == [["在庫管理が手作業"]]
    conversation = _reload(db_session, conversation_id)
    assert conversation.summary_embedding is None
    assert conversation.pain_points[0].embedding is not None
    assert result == "要約 0 件・課題 1 件"


def test_job_does_not_save_summary_vector_when_summary_changed(
    auth_client: TestClient,
    db_session: Session,
    worker_session: None,
    fake_embedder: FakeEmbedder,
) -> None:
    """変換の間に要約が変わったら、要約のベクトルを保存しないこと（EMB-15、T-04）。

    古い要約のベクトルを新しい要約の横に置くと、検索で書き換える前の内容に当たる。
    課題は要約の書き換えでは変わらない（PAIN）ので、課題のベクトルは保存する。
    """
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)
    _add_pain_points(db_session, conversation_id, ["在庫管理が手作業"])

    def rewrite_summary() -> None:
        conversation = db_session.get(Conversation, conversation_id)
        assert conversation is not None
        conversation.summary = "- 手で書き直した要約"
        db_session.commit()

    fake_embedder.before_return = rewrite_summary

    result = embeddings_task.embed_conversation(conversation_id)

    conversation = _reload(db_session, conversation_id)
    assert conversation.summary_embedding is None
    assert conversation.pain_points[0].embedding is not None
    assert result == "要約 0 件・課題 1 件"


def test_job_skips_replaced_pain_points(
    auth_client: TestClient,
    db_session: Session,
    worker_session: None,
    fake_embedder: FakeEmbedder,
) -> None:
    """変換の間に課題が入れ替わったら、消えた課題のベクトルを保存しないこと（EMB-15、T-05）。

    新しい課題の行は、その課題の文章から作ったベクトルを持つべきなので、
    古い課題のベクトルを入れずに NULL のまま残す（次のジョブが作る）。
    """
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)
    _add_pain_points(db_session, conversation_id, ["在庫管理が手作業"])

    def replace_pain_points() -> None:
        db_session.query(PainPoint).filter_by(conversation_id=conversation_id).delete()
        db_session.add(
            PainPoint(conversation_id=conversation_id, position=0, text="採用が進まない")
        )
        db_session.commit()

    fake_embedder.before_return = replace_pain_points

    result = embeddings_task.embed_conversation(conversation_id)

    conversation = _reload(db_session, conversation_id)
    assert [p.text for p in conversation.pain_points] == ["採用が進まない"]
    assert conversation.pain_points[0].embedding is None
    assert conversation.summary_embedding is not None
    assert result == "要約 1 件・課題 0 件"


def test_job_locks_the_conversation(
    auth_client: TestClient, worker_session: None, fake_embedder: FakeEmbedder
) -> None:
    """保存の前に会話記録の行をロックすること（EMB-15、T-06）。

    理由は課題の抽出のジョブと同じ（PAIN-16。tests/test_pain_points.py の同名のテスト）。
    確かめてから書き込むまでの間に、要約の書き換えや録音の送り直しが割り込まないようにする。
    """
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)

    with collect_sql() as statements:
        embeddings_task.embed_conversation(conversation_id)

    assert any("FROM conversations" in s and "FOR UPDATE" in s for s in statements), statements


def test_job_does_nothing_for_missing_conversation(
    worker_session: None, fake_embedder: FakeEmbedder
) -> None:
    """会話記録が無い場合は、何もせずに成功として終わること（EMB-16、T-07）。"""
    assert embeddings_task.embed_conversation(999_999) == "会話記録が見つかりません"
    assert fake_embedder.calls == []


def test_job_fails_when_ollama_is_unreachable(
    auth_client: TestClient,
    db_session: Session,
    worker_session: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ollama に接続できないとき、ジョブが失敗し、何も保存しないこと（EMB-17、T-08）。

    例外が外に出れば、RQ がジョブを failed にする。
    """
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)
    broken = get_settings().model_copy(update={"ollama_url": "http://127.0.0.1:9"})
    monkeypatch.setattr(embeddings_task, "get_settings", lambda: broken)

    with pytest.raises(OllamaError):
        embeddings_task.embed_conversation(conversation_id)
    assert _reload(db_session, conversation_id).summary_embedding is None


def test_job_result_contains_no_text(
    auth_client: TestClient,
    db_session: Session,
    worker_session: None,
    fake_embedder: FakeEmbedder,
) -> None:
    """ジョブの戻り値に、要約・課題の本文もベクトルの値も含まれないこと（EMB-18、T-09）。

    戻り値は Redis に残り、GET /jobs/{id} で返る（JOB-11）。
    """
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)
    _add_pain_points(db_session, conversation_id, ["在庫管理が手作業"])

    result = embeddings_task.embed_conversation(conversation_id)

    assert "在庫" not in result
    assert "0.1" not in result


# ======================================================== 課題の抽出からの連携（EMB-12・EMB-13）


@pytest.fixture
def pain_points_worker(
    db_session: Session, job_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """課題の抽出のジョブを、テストの DB・テスト用の Redis（DB 15）で動かす。

    get_settings を差し替える理由:
        抽出のジョブは自分で get_settings() を呼び、その redis_url にベクトルのジョブを積む。
        差し替えないと、開発用の Redis（DB 0）に積んでしまう。
    """

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(pain_points_task, "SessionLocal", session_factory)
    monkeypatch.setattr(pain_points_task, "get_settings", lambda: job_settings)


def _fake_pain_points(monkeypatch: pytest.MonkeyPatch, result: list[str]) -> None:
    monkeypatch.setattr(
        pain_points_task,
        "extract_pain_points_from_summary",
        lambda summary, *, settings=None: result,
    )


def _embedding_jobs(settings: Settings) -> list[Any]:
    """キューに積まれたベクトルのジョブだけを取り出す。"""
    return [
        job
        for job in get_queue(settings).get_jobs()
        if job.func_name == "app.workers.tasks.embeddings.embed_conversation"
    ]


@pytest.mark.parametrize("points", [["在庫管理が手作業", "採用が進まない"], []])
def test_pain_points_job_enqueues_the_embedding_job(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    job_settings: Settings,
    pain_points_worker: None,
    monkeypatch: pytest.MonkeyPatch,
    points: list[str],
) -> None:
    """課題を保存したら、積んだ人の user_id でベクトルのジョブを積むこと（EMB-12・EMB-13、T-10）。

    課題が 0 件でも積む。要約のベクトルは課題の有無によらず要るため。
    """
    _fake_pain_points(monkeypatch, points)
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)

    pain_points_task.extract_pain_points(conversation_id, logged_in_user.id)

    jobs = _embedding_jobs(job_settings)
    assert len(jobs) == 1
    assert jobs[0].args == (conversation_id,)
    assert jobs[0].meta["user_id"] == logged_in_user.id


def test_pain_points_job_does_not_enqueue_when_not_saved(
    auth_client: TestClient,
    db_session: Session,
    logged_in_user: LoggedInUser,
    job_settings: Settings,
    pain_points_worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """課題を保存しなかったときは、ベクトルのジョブを積まないこと（EMB-12、T-11）。

    要約が無い・抽出の間に要約が変わった（PAIN-16・PAIN-17）。
    後者では、要約を書き換えた側（PATCH）が自分でベクトルのジョブを積む（EMB-10）。
    """
    card_id = _create_card(auth_client)
    no_summary_id = _create_conversation(auth_client, card_id)
    changed_id = _create_conversation(auth_client, card_id, summary=SUMMARY)

    def extract_and_rewrite(summary: str, *, settings: Settings | None = None) -> list[str]:
        conversation = db_session.get(Conversation, changed_id)
        assert conversation is not None
        conversation.summary = "- 手で書き直した要約"
        db_session.commit()
        return ["在庫管理が手作業"]

    monkeypatch.setattr(pain_points_task, "extract_pain_points_from_summary", extract_and_rewrite)

    pain_points_task.extract_pain_points(no_summary_id, logged_in_user.id)
    pain_points_task.extract_pain_points(changed_id, logged_in_user.id)

    assert _embedding_jobs(job_settings) == []


def test_pain_points_job_survives_redis_failure(
    auth_client: TestClient,
    db_session: Session,
    logged_in_user: LoggedInUser,
    pain_points_worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ベクトルのジョブを積めなくても、課題は保存して成功で終えること（EMB-12）。

    課題の保存は終わっているので、ジョブ全体を失敗にすると、
    「課題が無い」と誤解させる。ベクトルは NULL のまま残り、コマンドで作り直せる。
    """
    _fake_pain_points(monkeypatch, ["在庫管理が手作業"])

    def broken_enqueue(*args: Any, **kwargs: Any) -> Any:
        raise RedisError("Redis に繋がらない")

    monkeypatch.setattr(pain_points_task, "enqueue", broken_enqueue)
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)

    result = pain_points_task.extract_pain_points(conversation_id, logged_in_user.id)

    assert result.endswith("（ベクトルのジョブは積めませんでした）")
    saved = _reload(db_session, conversation_id).pain_points
    assert [p.text for p in saved] == ["在庫管理が手作業"]


# ======================================================== 古いベクトルを消すとき（EMB-09〜EMB-11）


def _conversation_with_vectors(client: TestClient, db: Session) -> int:
    """要約・課題ともにベクトルが作り済みの会話記録を作る。"""
    conversation_id = _create_conversation(client, _create_card(client), summary=SUMMARY)
    conversation = db.get(Conversation, conversation_id)
    assert conversation is not None
    conversation.summary_embedding = _vector(0.5)
    db.commit()
    _add_pain_points(db, conversation_id, ["在庫管理が手作業"], embedding=_vector(0.5))
    return conversation_id


def test_upload_clears_summary_vector(
    auth_client: TestClient, db_session: Session, audio_storage: Settings, job_settings: Settings
) -> None:
    """録音を送り直すと、要約のベクトルも消えること（EMB-09、T-12）。

    要約が空に戻る（SUM-16）のに、前の要約のベクトルが残ると、
    検索で前の録音の内容に当たり続ける。
    """
    conversation_id = _conversation_with_vectors(auth_client, db_session)

    response = auth_client.post(
        f"/conversations/{conversation_id}/audio",
        files={"file": ("recording.bin", b"\x00\x00\x00\x20ftypM4A dummy", "audio/mp4")},
    )

    assert response.status_code == 200, response.text
    assert _reload(db_session, conversation_id).summary_embedding is None


def test_patch_summary_clears_and_enqueues(
    auth_client: TestClient,
    db_session: Session,
    logged_in_user: LoggedInUser,
    job_settings: Settings,
) -> None:
    """PATCH で要約を変えると、ベクトルを消して作り直しのジョブを積むこと（EMB-10、T-13）。"""
    conversation_id = _conversation_with_vectors(auth_client, db_session)

    response = auth_client.patch(
        f"/conversations/{conversation_id}", json={"summary": "- 新しい要約"}
    )

    assert response.status_code == 200, response.text
    conversation = _reload(db_session, conversation_id)
    assert conversation.summary_embedding is None
    # 課題は PATCH で変わらないので、課題のベクトルは残す
    assert conversation.pain_points[0].embedding is not None
    jobs = _embedding_jobs(job_settings)
    assert len(jobs) == 1
    assert jobs[0].args == (conversation_id,)
    assert jobs[0].meta["user_id"] == logged_in_user.id


@pytest.mark.parametrize("summary", [None, "", "   "])
def test_patch_blank_summary_clears_without_enqueue(
    auth_client: TestClient, db_session: Session, job_settings: Settings, summary: str | None
) -> None:
    """PATCH で要約を NULL・空にすると、ベクトルを消し、ジョブは積まないこと（EMB-10、T-14）。

    変換する中身が無い（EMB-06）ので、積んでも何もしないジョブになる。
    """
    conversation_id = _conversation_with_vectors(auth_client, db_session)

    response = auth_client.patch(f"/conversations/{conversation_id}", json={"summary": summary})

    assert response.status_code == 200, response.text
    assert _reload(db_session, conversation_id).summary_embedding is None
    assert _embedding_jobs(job_settings) == []


@pytest.mark.parametrize("payload", [{"event_name": "◯◯展示会"}, {"summary": SUMMARY}])
def test_patch_without_summary_change_keeps_vector(
    auth_client: TestClient,
    db_session: Session,
    job_settings: Settings,
    payload: dict[str, str],
) -> None:
    """要約を送らない・同じ値を送ったときは、ベクトルを残し、ジョブも積まないこと（EMB-11、T-15）。

    クライアントが編集画面の全項目をそのまま送ってくる場合に、
    要約を変えていないのに毎回作り直すのは無駄になる。
    """
    conversation_id = _conversation_with_vectors(auth_client, db_session)

    response = auth_client.patch(f"/conversations/{conversation_id}", json=payload)

    assert response.status_code == 200, response.text
    assert _reload(db_session, conversation_id).summary_embedding is not None
    assert _embedding_jobs(job_settings) == []


def test_patch_survives_redis_failure(auth_client: TestClient, db_session: Session) -> None:
    """作り直しのジョブを積めなくても、編集は成功として 200 を返すこと（EMB-10、T-16）。

    利用者の編集そのものは保存できている。503 を返すと「保存されなかった」と誤解させる。
    ベクトルは NULL のまま残り、コマンド（EMB-20）で作り直せる。
    """
    conversation_id = _conversation_with_vectors(auth_client, db_session)
    # 誰も待ち受けていないポートの Redis。積もうとすると RedisError になる
    unreachable = get_settings().model_copy(update={"redis_url": "redis://127.0.0.1:1/15"})
    app: Any = auth_client.app
    app.dependency_overrides[get_job_queue] = lambda: get_queue(unreachable)

    response = auth_client.patch(
        f"/conversations/{conversation_id}", json={"summary": "- 新しい要約"}
    )

    assert response.status_code == 200, response.text
    assert response.json()["summary"] == "- 新しい要約"
    assert _reload(db_session, conversation_id).summary_embedding is None


# ================================================ 既にある会話記録のためのコマンド（EMB-20）


def test_enqueue_missing_targets_only_conversations_without_vectors(
    client: TestClient,
    auth_client: TestClient,
    db_session: Session,
    logged_in_user: LoggedInUser,
    job_settings: Settings,
) -> None:
    """ベクトルの足りない会話記録だけに、名刺の持ち主の user_id で積むこと（EMB-20、T-17）。

    要約が NULL でも、課題のベクトルが足りなければ対象にする
    （要約を消しても課題は残る。PATCH は課題を変えないため）。

    件数を「ちょうど 3」で確かめられる理由:
        db_session がテストの最初に全テーブルの行を消す（最後の rollback で元に戻る）ので、
        開発中に作った会話記録は対象に入らない（tests/conftest.py）。
    """
    card_id = _create_card(auth_client)
    missing_summary = _create_conversation(auth_client, card_id, summary=SUMMARY)
    done = _conversation_with_vectors(auth_client, db_session)
    only_pain_points = _create_conversation(auth_client, card_id)
    _add_pain_points(db_session, only_pain_points, ["在庫管理が手作業"])
    blank = _create_conversation(auth_client, card_id, summary="  ")

    other = log_in_new_user(client, "other@example.com")
    other_card = client.post("/cards", json={"name": "佐藤花子"}, headers=other.headers)
    assert other_card.status_code == 201, other_card.text
    other_conversation = client.post(
        f"/cards/{other_card.json()['id']}/conversations",
        json={"met_at": MET_AT, "summary": SUMMARY},
        headers=other.headers,
    )
    assert other_conversation.status_code == 201, other_conversation.text
    others = other_conversation.json()["id"]

    count = embeddings_task.enqueue_missing(db_session, settings=job_settings)

    jobs = _embedding_jobs(job_settings)
    assert count == len(jobs) == 3
    owners = {job.args[0]: job.meta["user_id"] for job in jobs}
    assert owners[missing_summary] == logged_in_user.id
    assert owners[only_pain_points] == logged_in_user.id
    assert owners[others] == other.id
    assert done not in owners
    assert blank not in owners
