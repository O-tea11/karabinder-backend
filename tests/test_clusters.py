"""課題のグループ分けのジョブのテスト（docs/specs/clusters.md §7）。

本物の Ollama は呼ばない（SUM-21 と同じ）。グループ名の生成を差し替え、
ベクトルはテストで決まった向きのものを直接入れる。
グループの質（関係の無い課題が混ざらないか・名前が合っているか）は手で確かめる（CLU-19）。

向きの作り方は tests/test_clustering.py と同じ（2 次元の角度。cos(20°) ≈ 0.94、cos(90°) = 0）。
"""

import math
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import RedisError
from rq.job import JobStatus
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.embeddings import EMBEDDING_DIMENSIONS
from app.core.ollama import OllamaError
from app.models.pain_point import PainPoint
from app.models.pain_point_cluster import PainPointCluster
from app.workers.queue import get_queue
from app.workers.tasks import clusters as clusters_task
from app.workers.tasks import embeddings as embeddings_task
from tests.auth_helpers import LoggedInUser, log_in_new_user

MET_AT = "2026-12-08T10:30:00+09:00"
SUMMARY = "- 在庫管理が手作業\n- 来週までに見積もりを送る"


def _at(degrees: float) -> list[float]:
    vector = [0.0] * EMBEDDING_DIMENSIONS
    vector[0] = math.cos(math.radians(degrees))
    vector[1] = math.sin(math.radians(degrees))
    return vector


def _create_card(client: TestClient, name: str = "山田太郎") -> int:
    card = client.post("/cards", json={"name": name})
    assert card.status_code == 201, card.text
    card_id: int = card.json()["id"]
    return card_id


def _create_conversation(client: TestClient, card_id: int) -> int:
    created = client.post(
        f"/cards/{card_id}/conversations", json={"met_at": MET_AT, "summary": SUMMARY}
    )
    assert created.status_code == 201, created.text
    conversation_id: int = created.json()["id"]
    return conversation_id


def _add_pain_point(
    db: Session, conversation_id: int, text: str, degrees: float | None, *, position: int = 0
) -> int:
    """課題を DB に直接入れる。degrees が None ならベクトルは NULL（まだ作っていない）。"""
    row = PainPoint(
        conversation_id=conversation_id,
        position=position,
        text=text,
        embedding=None if degrees is None else _at(degrees),
    )
    db.add(row)
    db.commit()
    return row.id


def _card_with_pain_point(
    client: TestClient, db: Session, text: str, degrees: float | None
) -> tuple[int, int]:
    """名刺を 1 枚作り、課題を 1 件付ける。(名刺の ID, 課題の ID) を返す。"""
    card_id = _create_card(client, text)
    pain_point_id = _add_pain_point(db, _create_conversation(client, card_id), text, degrees)
    return card_id, pain_point_id


def _clusters(db: Session, owner_id: int) -> dict[str, set[str]]:
    """そのユーザーのグループ名 → 課題の文の集合。"""
    db.expire_all()
    rows = db.execute(
        select(PainPointCluster.name, PainPoint.text)
        .join(PainPoint, PainPoint.cluster_id == PainPointCluster.id)
        .where(PainPointCluster.owner_id == owner_id)
    ).all()
    result: dict[str, set[str]] = {}
    for name, text in rows:
        result.setdefault(name, set()).add(text)
    return result


@contextmanager
def collect_sql() -> Iterator[list[str]]:
    statements: list[str] = []

    def before_cursor_execute(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(Engine, "before_cursor_execute", before_cursor_execute)


@pytest.fixture
def worker_session(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """ジョブが開く DB セッションを、テストのセッションに差し替える。

    理由は tests/test_embeddings.py の同名のフィクスチャと同じ。
    """

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(clusters_task, "SessionLocal", session_factory)


class FakeNamer:
    """グループ名の生成を差し替える。渡された課題の一覧を記録し、「グループ1」から順に返す。"""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.result: str | None = "unset"
        self.before_return: Any = None

    def __call__(self, pain_points: list[str], *, settings: Settings | None = None) -> str | None:
        self.calls.append(list(pain_points))
        if self.before_return is not None:
            self.before_return()
        if self.result != "unset":
            return self.result
        return f"グループ{len(self.calls)}"


@pytest.fixture
def fake_namer(monkeypatch: pytest.MonkeyPatch) -> FakeNamer:
    fake = FakeNamer()
    monkeypatch.setattr(clusters_task, "name_cluster", fake)
    return fake


# ======================================================== ジョブ（CLU-05〜CLU-16）


def test_job_saves_groups_and_membership(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    worker_session: None,
    fake_namer: FakeNamer,
) -> None:
    """近い課題をまとめて保存し、課題に所属を書くこと（CLU-05・CLU-13、T-04）。"""
    _card_with_pain_point(auth_client, db_session, "在庫管理が手作業", 0)
    _card_with_pain_point(auth_client, db_session, "棚卸しが大変", 10)
    _card_with_pain_point(auth_client, db_session, "採用が進まない", 90)
    _card_with_pain_point(auth_client, db_session, "応募が来ない", 100)
    _, alone_id = _card_with_pain_point(auth_client, db_session, "海外とのやり取り", 200)
    # ベクトルがまだ無い課題は比べない
    _card_with_pain_point(auth_client, db_session, "まだベクトルが無い", None)

    result = clusters_task.cluster_pain_points(logged_in_user.id)

    assert _clusters(db_session, logged_in_user.id) == {
        "グループ1": {"在庫管理が手作業", "棚卸しが大変"},
        "グループ2": {"採用が進まない", "応募が来ない"},
    }
    alone = db_session.get(PainPoint, alone_id)
    assert alone is not None and alone.cluster_id is None
    assert result == "グループ 2 件・課題 4 件"


def test_job_skips_groups_within_one_card(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    worker_session: None,
    fake_namer: FakeNamer,
) -> None:
    """1 枚の名刺の課題だけのまとまりは保存しないこと（CLU-06、T-05）。"""
    card_id = _create_card(auth_client)
    _add_pain_point(db_session, _create_conversation(auth_client, card_id), "在庫管理が手作業", 0)
    _add_pain_point(db_session, _create_conversation(auth_client, card_id), "棚卸しが大変", 5)
    _card_with_pain_point(auth_client, db_session, "採用が進まない", 90)

    result = clusters_task.cluster_pain_points(logged_in_user.id)

    assert _clusters(db_session, logged_in_user.id) == {}
    assert fake_namer.calls == []
    assert result == "グループ 0 件・課題 0 件"


def test_job_ignores_other_users(
    client: TestClient,
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    worker_session: None,
    fake_namer: FakeNamer,
) -> None:
    """他のユーザーの課題とは比べず、他のユーザーのグループにも触らないこと（CLU-03、T-06）。"""
    _card_with_pain_point(auth_client, db_session, "在庫管理が手作業", 0)
    _card_with_pain_point(auth_client, db_session, "採用が進まない", 90)

    other = log_in_new_user(client, "other@example.com")
    client.headers.update(other.headers)
    _card_with_pain_point(client, db_session, "他人の在庫の課題", 1)
    db_session.add(PainPointCluster(owner_id=other.id, name="他人のグループ"))
    db_session.commit()

    clusters_task.cluster_pain_points(logged_in_user.id)

    assert _clusters(db_session, logged_in_user.id) == {}
    remaining = db_session.scalars(
        select(PainPointCluster.name).where(PainPointCluster.owner_id == other.id)
    ).all()
    assert remaining == ["他人のグループ"]


def test_job_rebuilds_and_reuses_names(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    worker_session: None,
    fake_namer: FakeNamer,
) -> None:
    """作り直すと全部入れ替わり、半分以上が前と同じグループは名前を使い回すこと（CLU-08、T-07）。"""
    _card_with_pain_point(auth_client, db_session, "在庫管理が手作業", 0)
    _card_with_pain_point(auth_client, db_session, "棚卸しが大変", 10)
    clusters_task.cluster_pain_points(logged_in_user.id)
    assert len(fake_namer.calls) == 1

    # 同じグループに 1 件増える（3 件のうち 2 件が前のグループ）
    _card_with_pain_point(auth_client, db_session, "在庫の数が合わない", 5)
    # 新しいグループもできる（前のグループの課題を持たない）
    _card_with_pain_point(auth_client, db_session, "採用が進まない", 90)
    _card_with_pain_point(auth_client, db_session, "応募が来ない", 100)
    clusters_task.cluster_pain_points(logged_in_user.id)

    assert _clusters(db_session, logged_in_user.id) == {
        "グループ1": {"在庫管理が手作業", "棚卸しが大変", "在庫の数が合わない"},
        "グループ2": {"採用が進まない", "応募が来ない"},
    }
    # 名前を作ったのは新しいグループの分だけ
    assert len(fake_namer.calls) == 2
    assert set(fake_namer.calls[1]) == {"採用が進まない", "応募が来ない"}
    count = db_session.scalars(
        select(PainPointCluster).where(PainPointCluster.owner_id == logged_in_user.id)
    ).all()
    assert len(count) == 2


def test_job_reuses_an_old_name_only_once_when_a_group_splits(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    worker_session: None,
    fake_namer: FakeNamer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """前のグループが 2 つに分かれたら、名前を使い回すのは片方だけにすること（CLU-08）。"""
    for text, degrees in [("在庫1", 0), ("在庫2", 10), ("採用1", 90), ("採用2", 100)]:
        _card_with_pain_point(auth_client, db_session, text, degrees)
    # しきい値を下げて、4 件を 1 つのグループにする（cos(100°) は負なので、ほぼ 0 まで下げる）
    loose = clusters_task.get_settings().model_copy(update={"cluster_min_similarity": -1.0})
    monkeypatch.setattr(clusters_task, "get_settings", lambda: loose)
    clusters_task.cluster_pain_points(logged_in_user.id)
    assert list(_clusters(db_session, logged_in_user.id)) == ["グループ1"]

    strict = loose.model_copy(update={"cluster_min_similarity": 0.7})
    monkeypatch.setattr(clusters_task, "get_settings", lambda: strict)
    clusters_task.cluster_pain_points(logged_in_user.id)

    assert _clusters(db_session, logged_in_user.id) == {
        "グループ1": {"在庫1", "在庫2"},
        "グループ2": {"採用1", "採用2"},
    }
    assert len(fake_namer.calls) == 2


def test_job_limits_generated_names_per_run(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    worker_session: None,
    fake_namer: FakeNamer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1 回の作り直しでモデルに作らせる名前は上限まで、残りは真ん中の課題の文にすること（CLU-20）。

    上限が無いと、グループの多い人の最初の作り直しが時間の上限（60 分）を超え、
    何も保存されないまま毎回やり直しになる（前の名前が無いので使い回せない）。
    """
    monkeypatch.setattr(clusters_task, "MAX_GENERATED_NAMES", 2)
    # 0°・40°・80° の 3 方向に 2 枚ずつ。しきい値を 0.95 にして、方向ごとにだけまとめる
    # （同じ方向の 2 枚は cos1° ≈ 0.9998、隣の方向とは cos40° ≈ 0.77）
    strict = clusters_task.get_settings().model_copy(update={"cluster_min_similarity": 0.95})
    monkeypatch.setattr(clusters_task, "get_settings", lambda: strict)
    for degrees in (0, 40, 80):
        _card_with_pain_point(auth_client, db_session, f"{degrees}度の課題A", degrees)
        _card_with_pain_point(auth_client, db_session, f"{degrees}度の課題B", degrees + 1)

    result = clusters_task.cluster_pain_points(logged_in_user.id)

    assert len(fake_namer.calls) == 2
    names = set(_clusters(db_session, logged_in_user.id))
    assert names == {"グループ1", "グループ2", "80度の課題A"}
    assert result == "グループ 3 件・課題 6 件"


def test_job_uses_the_central_pain_point_when_no_name(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    worker_session: None,
    fake_namer: FakeNamer,
) -> None:
    """使える名前が出なかったときは、真ん中の課題の文を名前にすること（CLU-10、T-03）。"""
    fake_namer.result = None
    _card_with_pain_point(auth_client, db_session, "在庫管理が手作業", 0)
    _card_with_pain_point(auth_client, db_session, "在庫の数が合わない", 10)
    _card_with_pain_point(auth_client, db_session, "棚卸しが大変", 20)

    clusters_task.cluster_pain_points(logged_in_user.id)

    assert list(_clusters(db_session, logged_in_user.id)) == ["在庫の数が合わない"]


def test_job_locks_the_user(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    worker_session: None,
    fake_namer: FakeNamer,
) -> None:
    """保存の前にユーザーの行をロックすること（CLU-13、T-08）。

    FOR UPDATE ではなく FOR NO KEY UPDATE にする理由:
        名刺を作るとき、外部キーの確かめで users の行に FOR KEY SHARE のロックがかかる。
        FOR UPDATE はそれとぶつかり、作り直しの間は名刺を作れなくなる。
        FOR NO KEY UPDATE なら、作り直し同士だけがぶつかる。
    """
    _card_with_pain_point(auth_client, db_session, "在庫管理が手作業", 0)
    _card_with_pain_point(auth_client, db_session, "棚卸しが大変", 10)

    with collect_sql() as statements:
        clusters_task.cluster_pain_points(logged_in_user.id)

    assert any("FROM users" in s and "FOR NO KEY UPDATE" in s for s in statements), statements


def test_job_survives_pain_points_deleted_while_naming(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    worker_session: None,
    fake_namer: FakeNamer,
) -> None:
    """名前を作っている間に消えた課題があっても、残りで保存すること（CLU-13、T-09）。"""
    _card_with_pain_point(auth_client, db_session, "在庫管理が手作業", 0)
    _card_with_pain_point(auth_client, db_session, "棚卸しが大変", 5)
    _, deleted_id = _card_with_pain_point(auth_client, db_session, "在庫の数が合わない", 10)

    def delete_one() -> None:
        row = db_session.get(PainPoint, deleted_id)
        assert row is not None
        db_session.delete(row)
        db_session.commit()

    fake_namer.before_return = delete_one

    result = clusters_task.cluster_pain_points(logged_in_user.id)

    assert _clusters(db_session, logged_in_user.id) == {
        "グループ1": {"在庫管理が手作業", "棚卸しが大変"}
    }
    assert result == "グループ 1 件・課題 2 件"


def test_job_drops_a_group_left_with_one_card(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    worker_session: None,
    fake_namer: FakeNamer,
) -> None:
    """消えた課題のせいで 1 枚の名刺だけになったグループは保存しないこと（CLU-06・CLU-13）。"""
    _card_with_pain_point(auth_client, db_session, "在庫管理が手作業", 0)
    _, deleted_id = _card_with_pain_point(auth_client, db_session, "棚卸しが大変", 5)

    def delete_one() -> None:
        row = db_session.get(PainPoint, deleted_id)
        assert row is not None
        db_session.delete(row)
        db_session.commit()

    fake_namer.before_return = delete_one

    assert clusters_task.cluster_pain_points(logged_in_user.id) == "グループ 0 件・課題 0 件"
    assert _clusters(db_session, logged_in_user.id) == {}


def test_job_does_not_overwrite_a_newer_rebuild(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    worker_session: None,
    fake_namer: FakeNamer,
) -> None:
    """名前を作っている間に、ほかの作り直しが先に保存したら、書き込まずに終えること（CLU-13）。

    worker が 2 つあると、先に始まった作り直し（古いデータを読んだもの）が、
    あとから始まった作り直し（新しいデータを読んだもの）の結果を上書きしうる。
    """
    _card_with_pain_point(auth_client, db_session, "在庫管理が手作業", 0)
    _card_with_pain_point(auth_client, db_session, "棚卸しが大変", 10)

    def newer_rebuild_finishes() -> None:
        db_session.add(PainPointCluster(owner_id=logged_in_user.id, name="新しい作り直し"))
        db_session.commit()

    fake_namer.before_return = newer_rebuild_finishes

    result = clusters_task.cluster_pain_points(logged_in_user.id)

    assert result == "ほかの作り直しが先に保存したため、保存しませんでした"
    names = db_session.scalars(
        select(PainPointCluster.name).where(PainPointCluster.owner_id == logged_in_user.id)
    ).all()
    assert names == ["新しい作り直し"]


def test_job_does_nothing_for_missing_user(worker_session: None, fake_namer: FakeNamer) -> None:
    """ユーザーが無い場合は、何もせずに成功として終わること（CLU-14、T-10）。"""
    assert clusters_task.cluster_pain_points(999_999) == "ユーザーが見つかりません"


def test_job_fails_and_keeps_old_groups_when_ollama_is_down(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    worker_session: None,
    fake_namer: FakeNamer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ollama に繋がらないときはジョブを失敗させ、前のグループを残すこと（CLU-15、T-11）。"""
    _card_with_pain_point(auth_client, db_session, "在庫管理が手作業", 0)
    _card_with_pain_point(auth_client, db_session, "棚卸しが大変", 10)
    clusters_task.cluster_pain_points(logged_in_user.id)
    _card_with_pain_point(auth_client, db_session, "採用が進まない", 90)
    _card_with_pain_point(auth_client, db_session, "応募が来ない", 100)

    def unreachable(pain_points: list[str], *, settings: Settings | None = None) -> str | None:
        raise OllamaError("Ollama に接続できません")

    monkeypatch.setattr(clusters_task, "name_cluster", unreachable)

    with pytest.raises(OllamaError):
        clusters_task.cluster_pain_points(logged_in_user.id)

    assert _clusters(db_session, logged_in_user.id) == {
        "グループ1": {"在庫管理が手作業", "棚卸しが大変"}
    }


def test_job_result_contains_no_text_or_names(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    worker_session: None,
    fake_namer: FakeNamer,
) -> None:
    """戻り値に課題の本文もグループ名も含めないこと（CLU-16、T-12）。"""
    fake_namer.result = "在庫管理の手間"
    _card_with_pain_point(auth_client, db_session, "在庫管理が手作業", 0)
    _card_with_pain_point(auth_client, db_session, "棚卸しが大変", 10)

    result = clusters_task.cluster_pain_points(logged_in_user.id)

    assert result == "グループ 1 件・課題 2 件"
    for secret in ("在庫管理の手間", "在庫管理が手作業", "棚卸しが大変"):
        assert secret not in result


# ======================================================== 作り直しを積む（CLU-11・CLU-12・CLU-18）


def _cluster_jobs(settings: Settings) -> list[Any]:
    return [
        job
        for job in get_queue(settings).get_jobs()
        if job.func_name == "app.workers.tasks.clusters.cluster_pain_points"
    ]


@pytest.fixture
def embeddings_worker(
    db_session: Session, job_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ベクトルのジョブを、テストのセッションとテスト用の Redis で動かす。"""

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(embeddings_task, "SessionLocal", session_factory)
    monkeypatch.setattr(embeddings_task, "get_settings", lambda: job_settings)
    monkeypatch.setattr(
        embeddings_task,
        "embed_texts",
        lambda texts, *, settings=None: [_at(0) for _ in texts],
    )


def test_embedding_job_enqueues_the_rebuild(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    job_settings: Settings,
    embeddings_worker: None,
) -> None:
    """課題のベクトルを保存したら、持ち主の作り直しを積むこと（CLU-11・CLU-17、T-13）。"""
    conversation_id = _create_conversation(auth_client, _create_card(auth_client))
    _add_pain_point(db_session, conversation_id, "在庫管理が手作業", None)

    embeddings_task.embed_conversation(conversation_id)

    jobs = _cluster_jobs(job_settings)
    assert len(jobs) == 1
    assert jobs[0].args == (logged_in_user.id,)
    assert jobs[0].meta["user_id"] == logged_in_user.id
    assert jobs[0].timeout == 60 * 60


def test_embedding_job_does_not_enqueue_without_pain_points(
    auth_client: TestClient, job_settings: Settings, embeddings_worker: None
) -> None:
    """要約のベクトルだけを保存したときは積まないこと（グループ分けに使うのは課題だけ。T-13）。"""
    conversation_id = _create_conversation(auth_client, _create_card(auth_client))

    assert embeddings_task.embed_conversation(conversation_id) == "要約 1 件・課題 0 件"

    assert _cluster_jobs(job_settings) == []


def test_embedding_job_survives_redis_failure(
    auth_client: TestClient,
    db_session: Session,
    embeddings_worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """作り直しを積めなくても、ベクトルのジョブは成功のまま終えること（CLU-11）。"""
    conversation_id = _create_conversation(auth_client, _create_card(auth_client))
    _add_pain_point(db_session, conversation_id, "在庫管理が手作業", None)

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RedisError("Redis に接続できません")

    monkeypatch.setattr(embeddings_task, "enqueue_cluster_rebuild", broken)

    result = embeddings_task.embed_conversation(conversation_id)

    assert result == "要約 1 件・課題 1 件（グループの作り直しは積めませんでした）"


def test_rebuild_is_not_enqueued_twice_while_waiting(job_settings: Settings) -> None:
    """待っている作り直しがあれば積まず、始まったあとなら積むこと（CLU-12、T-14）。"""
    first = clusters_task.enqueue_cluster_rebuild(1, settings=job_settings)
    assert first is not None
    assert clusters_task.enqueue_cluster_rebuild(1, settings=job_settings) is None
    # 別のユーザーの分は別に積む
    assert clusters_task.enqueue_cluster_rebuild(2, settings=job_settings) is not None

    first.set_status(JobStatus.STARTED)
    second = clusters_task.enqueue_cluster_rebuild(1, settings=job_settings)

    assert second is not None and second.id != first.id
    assert len(_cluster_jobs(job_settings)) == 3


def test_enqueue_all_enqueues_one_job_per_user(
    client: TestClient,
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    job_settings: Settings,
) -> None:
    """--all で、課題のベクトルを持つユーザーごとに 1 件ずつ積むこと（CLU-18、T-15）。"""
    _card_with_pain_point(auth_client, db_session, "在庫管理が手作業", 0)
    _card_with_pain_point(auth_client, db_session, "棚卸しが大変", 10)

    other = log_in_new_user(client, "other@example.com")
    client.headers.update(other.headers)
    # ベクトルがまだ無いユーザーは積まない
    _card_with_pain_point(client, db_session, "まだベクトルが無い", None)

    count = clusters_task.enqueue_all(db_session, settings=job_settings)

    assert count == 1
    assert [job.args for job in _cluster_jobs(job_settings)] == [(logged_in_user.id,)]


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["{user}"], "ジョブを積みました"),
        (["--all"], "1 件のジョブを積みました"),
    ],
)
def test_command_enqueues_jobs(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    job_settings: Settings,
    worker_session: None,
    argv: list[str],
    expected: str,
) -> None:
    """コマンドが、1 人分・全員分のジョブを積むこと（CLU-18、T-15）。"""
    _card_with_pain_point(auth_client, db_session, "在庫管理が手作業", 0)

    message = clusters_task.main(
        [arg.format(user=logged_in_user.id) for arg in argv], settings=job_settings
    )

    assert message.startswith(expected)
    assert [job.args for job in _cluster_jobs(job_settings)] == [(logged_in_user.id,)]


@pytest.mark.parametrize("argv", [[], ["abc"], ["1", "2"], ["--missing"]])
def test_command_rejects_wrong_arguments(argv: list[str], job_settings: Settings) -> None:
    with pytest.raises(SystemExit, match="使い方"):
        clusters_task.main(argv, settings=job_settings)
