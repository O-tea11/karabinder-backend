"""会話からの課題の抽出（Issue #27）のテスト。

仕様書 docs/specs/pain-points.md §8 の受け入れ条件に対応する。

本物の LLM を呼ばない理由は tests/test_summary.py と同じ（SUM-21）。
    LLM を呼ぶ部分（app/core/pain_points.py の extract_pain_points_from_summary）は差し替え、
    前後のつなぎ（要約を読む → 抜き出す → pain_points を入れ替える）を本物の DB・Redis で確かめる。
    出力の整え方（PAIN-11）は LLM を必要としないので、関数だけを直接呼んで確かめる。
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import RedisError
from sqlalchemy import event, func, insert, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core import storage as storage_module
from app.core.config import Settings, get_settings
from app.core.ollama import OllamaError
from app.core.pain_points import (
    MAX_PAIN_POINT_CHARS,
    MAX_PAIN_POINTS,
    extract_pain_points_from_summary,
    parse_pain_points,
)
from app.models.conversation import Conversation
from app.models.pain_point import PainPoint
from app.workers.queue import get_queue
from app.workers.tasks import pain_points as pain_points_task
from app.workers.tasks import summarize as summarize_task
from tests.auth_helpers import LoggedInUser

MET_AT = "2026-12-08T10:30:00+09:00"
SUMMARY = "- 在庫管理が手作業で、月末の棚卸しに 2 日かかっている\n- 来週までに見積もりを送る"


@pytest.fixture
def worker_session(
    db_session: Session, job_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ジョブが開く DB セッションを、テストのセッションに差し替える。

    理由は tests/test_summary.py の同名のフィクスチャと同じ
    （worker は SessionLocal で自分でセッションを開くので、
    コミットしていないテストのデータが見えない）。

    get_settings も差し替える理由:
        ジョブは課題を保存したあと、get_settings() の redis_url にベクトルのジョブを積む
        （EMB-12）。差し替えないと、開発用の Redis（DB 0）に積んでしまう。
    """

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(pain_points_task, "SessionLocal", session_factory)
    monkeypatch.setattr(pain_points_task, "get_settings", lambda: job_settings)


class FakeExtractor:
    """課題の抽出を、決まった一覧を返すものに差し替える（SUM-21 と同じ考え方）。

    received には渡された要約を記録する。
    ジョブが「DB から読んだ要約を渡している」ことを確かめるために使う。
    before_return を渡すと、返す直前に呼ぶ（生成の間に要約が変わる場面を作るため）。
    """

    def __init__(self, result: list[str]) -> None:
        self.result = result
        self.received: list[str] = []
        self.before_return: Callable[[], None] | None = None

    def __call__(self, summary: str, *, settings: Settings | None = None) -> list[str]:
        self.received.append(summary)
        if self.before_return is not None:
            self.before_return()
        return self.result


def _fake_extractor(monkeypatch: pytest.MonkeyPatch, result: list[str]) -> FakeExtractor:
    """差し替える先をジョブのモジュールの名前にする理由は tests/test_summary.py と同じ
    （from ... import で取り込んだ名前は、取り込んだ側に束縛される）。"""
    fake = FakeExtractor(result)
    monkeypatch.setattr(pain_points_task, "extract_pain_points_from_summary", fake)
    return fake


def _pain_points_of(client: TestClient, conversation_id: int) -> list[str]:
    response = client.get(f"/conversations/{conversation_id}")
    assert response.status_code == 200, response.text
    points: list[str] = response.json()["pain_points"]
    return points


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


def _add_pain_points(db: Session, conversation_id: int, texts: list[str]) -> None:
    """課題を DB に直接入れる（抽出のジョブを通さずに API の形を確かめるため）。

    position を逆順に入れる理由:
        挿入の順ではなく position の順で返すことを確かめたいので、
        わざと「後ろのものから」入れる。
    """
    for position in reversed(range(len(texts))):
        db.add(PainPoint(conversation_id=conversation_id, position=position, text=texts[position]))
    db.commit()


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


# ================================================================ 出力の整え方（PAIN-11・LLM 不要）


def test_parse_pain_points_keeps_bullets_only() -> None:
    """前置き・末尾の「。」・重複を落とし、記号を問わず箇条書きを読むこと（T-04）。"""
    text = "以下が課題です。\n- 在庫管理が手作業。\n・採用が進まない\n- 在庫管理が手作業\n"

    assert parse_pain_points(text) == ["在庫管理が手作業", "採用が進まない"]


def test_parse_pain_points_reads_numbered_lists() -> None:
    """番号付きの一覧も箇条書きとして読むこと。

    「- で始める」と指示しても、モデルは番号を振って返すことがある。
    読めないと、課題が話されているのに 0 件になる。
    """
    assert parse_pain_points("1. 在庫管理が手作業\n2) 採用が進まない") == [
        "在庫管理が手作業",
        "採用が進まない",
    ]


def test_parse_pain_points_drops_labels() -> None:
    """要約の書き方を引きずった「相手の課題:」などの見出しを外すこと。"""
    assert parse_pain_points("- 相手の課題: 在庫管理が手作業\n- 課題：採用が進まない") == [
        "在庫管理が手作業",
        "採用が進まない",
    ]


def test_parse_pain_points_limits_count_and_length() -> None:
    """6 件目以降を捨て、長すぎる行を切ること（PAIN-05・PAIN-11、T-04）。"""
    many = "\n".join(f"- 課題 {i}" for i in range(1, 8))
    assert parse_pain_points(many) == [f"課題 {i}" for i in range(1, MAX_PAIN_POINTS + 1)]

    long_line = "あ" * 150
    assert parse_pain_points(f"- {long_line}") == ["あ" * MAX_PAIN_POINT_CHARS]


@pytest.mark.parametrize(
    "text",
    [
        "なし",
        "- なし。",
        "特になし",
        "- 課題はありません",
        "- 課題なし",
        "- 該当なし",
        "- 特にない",
        "- 課題は書かれていません",
        "- 要約には課題が書かれていません",
        "- 見当たりません",
        "- なし（課題の記載なし）",
        "---",
        "**相手の課題:**",
    ],
)
def test_parse_pain_points_treats_none_as_empty(text: str) -> None:
    """「なし」とその言い換えを、課題として保存しないこと（PAIN-10、T-02）。"""
    assert parse_pain_points(text) == []


def test_parse_pain_points_drops_consideration_status() -> None:
    """「〜を検討中」の行を課題として残さないこと（PAIN-08）。

    要約には検討の状況も書かれている。プロンプトで書かないよう指示しても、
    qwen2.5:3b は「管理システムの導入を検討中」を課題として出した（docs/20-pain-points.md §6）。
    """
    text = "- 在庫管理が手作業\n- 管理システムの導入を検討中\n- 外注を検討している"

    assert parse_pain_points(text) == ["在庫管理が手作業"]


def test_parse_pain_points_keeps_real_pain_points_ending_in_negatives() -> None:
    """「〜ません」「〜ない」で終わる本物の課題は残すこと。

    「なし」の言い換えを捨てるときに、文末だけで判断すると
    「予算がありません」「人が集まらない」のような課題まで消えてしまう。
    """
    text = "- 予算がありません\n- 人が集まらない\n- 採用が進みません"

    assert parse_pain_points(text) == ["予算がありません", "人が集まらない", "採用が進みません"]


def test_parse_pain_points_strips_markdown_emphasis() -> None:
    """Markdown の太字（**・__）を外してから見出しと本文を読むこと。"""
    text = "- **課題**: 在庫管理が手作業\n- __採用が進まない__"

    assert parse_pain_points(text) == ["在庫管理が手作業", "採用が進まない"]


def test_parse_pain_points_without_bullets_is_empty() -> None:
    """箇条書きが 1 行も無い出力は 0 件にすること（PAIN-11、T-05）。

    要約（SUM-09）と違って先頭の行を使う逃げ道を置かない。
    「なし」の言い換えを課題として保存してしまうため。
    """
    assert parse_pain_points("在庫管理が手作業だそうです") == []


def test_extract_reports_an_unreachable_ollama() -> None:
    """Ollama に接続できないとき、空の一覧ではなく例外にすること（PAIN-18、T-11）。

    空で返すと「課題が無かった」と区別できず、そのまま 0 件で保存されてしまう。
    9 番ポート（discard）は使われていないので、接続はすぐに断られる。
    """
    broken = get_settings().model_copy(update={"ollama_url": "http://127.0.0.1:9"})

    with pytest.raises(OllamaError):
        extract_pain_points_from_summary(SUMMARY, settings=broken)


# ================================================================ API（PAIN-21・PAIN-22）


def test_card_detail_includes_pain_points(auth_client: TestClient, db_session: Session) -> None:
    """名刺の詳細と会話記録の API に、課題が position の順で入ること（T-12）。

    課題の無い会話記録では、項目を省かずに空の配列を返す
    （フロントが `?.` を書かずに済むように。CardDetailRead.conversations と同じ考え方）。
    """
    card_id = _create_card(auth_client)
    without = _create_conversation(auth_client, card_id, met_at="2026-12-01T10:00:00+09:00")
    with_points = _create_conversation(auth_client, card_id)
    _add_pain_points(db_session, with_points, ["在庫管理が手作業", "採用が進まない"])

    detail = auth_client.get(f"/cards/{card_id}")
    assert detail.status_code == 200, detail.text
    by_id = {c["id"]: c for c in detail.json()["conversations"]}
    assert by_id[with_points]["pain_points"] == ["在庫管理が手作業", "採用が進まない"]
    assert by_id[without]["pain_points"] == []

    listed = auth_client.get(f"/cards/{card_id}/conversations")
    assert listed.status_code == 200, listed.text
    listed_by_id = {c["id"]: c for c in listed.json()}
    assert listed_by_id[with_points]["pain_points"] == ["在庫管理が手作業", "採用が進まない"]

    one = auth_client.get(f"/conversations/{with_points}")
    assert one.status_code == 200, one.text
    assert one.json()["pain_points"] == ["在庫管理が手作業", "採用が進まない"]


def test_card_detail_loads_pain_points_in_one_query(
    auth_client: TestClient, db_session: Session
) -> None:
    """会話記録が何件あっても、課題を読む SELECT は 1 回だけであること（PAIN-22）。

    会話記録ごとに課題を読みに行くと、会話が 30 件ある名刺の詳細で
    問い合わせが 30 回増える（N+1 問題。docs/12 と app/crud/card.py の get_card_detail）。
    """
    card_id = _create_card(auth_client)
    for day in range(1, 4):
        conversation_id = _create_conversation(
            auth_client, card_id, met_at=f"2026-12-0{day}T10:00:00+09:00"
        )
        _add_pain_points(db_session, conversation_id, [f"課題 {day}-1", f"課題 {day}-2"])
    # 入れたときのオブジェクトがセッションに残っていると、SELECT せずに使い回されて
    # 数えられないため、いったん追い出す
    db_session.expire_all()

    with count_selects() as statements:
        response = auth_client.get(f"/cards/{card_id}")

    assert response.status_code == 200, response.text
    pain_point_selects = [s for s in statements if "FROM pain_points" in s]
    assert len(pain_point_selects) == 1, pain_point_selects


def test_upload_clears_pain_points(
    auth_client: TestClient, db_session: Session, audio_storage: Settings
) -> None:
    """録音を送り直すと、前の課題が消えること（PAIN-20、T-13）。

    課題は前の録音の要約から作ったものなので、残すと画面に古い内容が出る。
    """
    card_id = _create_card(auth_client)
    conversation_id = _create_conversation(auth_client, card_id, summary=SUMMARY)
    _add_pain_points(db_session, conversation_id, ["在庫管理が手作業"])

    response = auth_client.post(
        f"/conversations/{conversation_id}/audio",
        files={"file": ("recording.bin", b"\x00\x00\x00\x20ftypM4A dummy", "audio/mp4")},
    )

    assert response.status_code == 200, response.text
    assert response.json()["pain_points"] == []
    count = db_session.scalar(
        select(func.count())
        .select_from(PainPoint)
        .where(PainPoint.conversation_id == conversation_id)
    )
    assert count == 0


def test_upload_clears_pain_points_written_during_the_upload(
    auth_client: TestClient,
    db_session: Session,
    audio_storage: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """録音の保存中に書き込まれた課題も、送り直しで消えること（PAIN-20）。

    アップロードは、リクエストの最初に会話記録を読む（そのときに課題も読み込まれる）。
    録音の保存（数秒）の間に、前の録音の抽出のジョブが新しい課題を書き込むことがある。
    「読み込んだ課題」だけを消す作りだと、その課題が summary = NULL の横に残り、
    画面に古い録音の課題が出る。

    ここでは、録音を保存する処理の中で、ORM を通さずに行を 1 つ書き込んで再現する。
    """
    card_id = _create_card(auth_client)
    conversation_id = _create_conversation(auth_client, card_id, summary=SUMMARY)
    _add_pain_points(db_session, conversation_id, ["前からある課題"])
    original_put = storage_module.put_object

    def put_while_a_job_writes(*args: Any, **kwargs: Any) -> Any:
        result = original_put(*args, **kwargs)
        db_session.execute(
            insert(PainPoint).values(
                conversation_id=conversation_id, position=1, text="保存中に書かれた課題"
            )
        )
        return result

    monkeypatch.setattr(storage_module, "put_object", put_while_a_job_writes)

    response = auth_client.post(
        f"/conversations/{conversation_id}/audio",
        files={"file": ("recording.bin", b"\x00\x00\x00\x20ftypM4A dummy", "audio/mp4")},
    )

    assert response.status_code == 200, response.text
    assert response.json()["pain_points"] == []
    count = db_session.scalar(
        select(func.count())
        .select_from(PainPoint)
        .where(PainPoint.conversation_id == conversation_id)
    )
    assert count == 0


def test_deleting_conversation_deletes_pain_points(
    auth_client: TestClient, db_session: Session
) -> None:
    """会話記録を消すと、その課題も消えること（PAIN-05、T-14）。"""
    card_id = _create_card(auth_client)
    conversation_id = _create_conversation(auth_client, card_id)
    _add_pain_points(db_session, conversation_id, ["在庫管理が手作業", "採用が進まない"])

    response = auth_client.delete(f"/conversations/{conversation_id}")

    assert response.status_code == 204, response.text
    db_session.expire_all()
    count = db_session.scalar(select(func.count()).select_from(PainPoint))
    assert count == 0


# ================================================================ ジョブ（PAIN-15〜PAIN-19）


def test_job_saves_pain_points_in_order(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    worker_session: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ジョブが要約を読み、課題を並び順どおりに保存すること（PAIN-15、T-01）。"""
    fake = _fake_extractor(monkeypatch, ["在庫管理が手作業", "採用が進まない"])
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)

    result = pain_points_task.extract_pain_points(conversation_id, logged_in_user.id)

    assert result == "2 件"
    assert fake.received == [SUMMARY]
    assert _pain_points_of(auth_client, conversation_id) == ["在庫管理が手作業", "採用が進まない"]


def test_job_saves_nothing_when_there_are_no_pain_points(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    worker_session: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """課題が無ければ 0 件になり、ジョブは成功すること（PAIN-07、T-02）。"""
    _fake_extractor(monkeypatch, [])
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)

    assert pain_points_task.extract_pain_points(conversation_id, logged_in_user.id) == "0 件"
    assert _pain_points_of(auth_client, conversation_id) == []


def test_job_replaces_previous_pain_points(
    auth_client: TestClient,
    db_session: Session,
    logged_in_user: LoggedInUser,
    worker_session: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """もう一度動かすと、前の課題が全部入れ替わること（PAIN-15、T-03）。

    前の課題の position（0〜2）と新しい課題の position（0〜1）が重なる。
    古い行を消す前に新しい行を足すと、(conversation_id, position) の一意制約に当たる。
    """
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)
    _add_pain_points(db_session, conversation_id, ["古い課題 1", "古い課題 2", "古い課題 3"])
    _fake_extractor(monkeypatch, ["新しい課題 1", "新しい課題 2"])

    pain_points_task.extract_pain_points(conversation_id, logged_in_user.id)

    assert _pain_points_of(auth_client, conversation_id) == ["新しい課題 1", "新しい課題 2"]


def test_job_locks_the_conversation_before_replacing(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    worker_session: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """保存の前に会話記録の行をロックすること（PAIN-16・PAIN-20）。

    「要約が読んだときと同じか」を確かめてから書き込むまでの間に、
    録音の送り直しが要約を空にして課題を消すと、ジョブがそのあとで
    古い課題を書いてしまう。行をロックしておけば、送り直しはジョブが
    書き終えるまで待ち、そのあとで課題を消す（app/crud/conversation.py）。
    2 つの接続を同時に動かすテストは不安定になるので、ここでは
    ロックの問い合わせ（SELECT ... FOR UPDATE）を出していることを確かめる。
    """
    _fake_extractor(monkeypatch, ["在庫管理が手作業"])
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)

    with count_selects() as statements:
        pain_points_task.extract_pain_points(conversation_id, logged_in_user.id)

    assert any("FROM conversations" in s and "FOR UPDATE" in s for s in statements), statements


def test_job_does_nothing_for_missing_conversation_or_summary(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    worker_session: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """会話記録が無い・要約が無い場合は、抽出せずに成功として終わること（PAIN-17、T-06）。"""
    fake = _fake_extractor(monkeypatch, ["在庫管理が手作業"])
    without_summary = _create_conversation(auth_client, _create_card(auth_client))

    assert (
        pain_points_task.extract_pain_points(999_999, logged_in_user.id)
        == "会話記録が見つかりません"
    )
    assert (
        pain_points_task.extract_pain_points(without_summary, logged_in_user.id)
        == "要約がありません"
    )
    assert fake.received == []
    assert _pain_points_of(auth_client, without_summary) == []


def test_job_does_not_save_when_summary_changed(
    auth_client: TestClient,
    db_session: Session,
    logged_in_user: LoggedInUser,
    worker_session: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生成の間に要約が変わっていたら保存しないこと（PAIN-16、T-07）。

    録音が送り直された・要約が手で直された場合、読んだ要約から作った課題は
    今の要約の内容ではない。
    """
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)
    fake = _fake_extractor(monkeypatch, ["在庫管理が手作業"])

    def edit_summary() -> None:
        conversation = db_session.get(Conversation, conversation_id)
        assert conversation is not None
        conversation.summary = "- 手で直した要約"
        db_session.commit()

    fake.before_return = edit_summary

    result = pain_points_task.extract_pain_points(conversation_id, logged_in_user.id)

    assert result == "要約が変わったため保存しませんでした"
    assert _pain_points_of(auth_client, conversation_id) == []


def test_job_result_does_not_contain_pain_points(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    worker_session: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ジョブの戻り値に課題の本文が含まれないこと（PAIN-19、T-08）。

    戻り値は Redis に残り、GET /jobs/{id} で返る（JOB-11）。
    """
    _fake_extractor(monkeypatch, ["在庫管理が手作業"])
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)

    result = pain_points_task.extract_pain_points(conversation_id, logged_in_user.id)

    assert "在庫管理" not in result


def test_job_fails_when_ollama_is_unreachable(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    worker_session: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ollama に接続できないとき、ジョブが失敗すること（PAIN-18、T-11）。

    例外が外に出れば、RQ がジョブを failed にする。
    """
    conversation_id = _create_conversation(auth_client, _create_card(auth_client), summary=SUMMARY)
    broken = get_settings().model_copy(update={"ollama_url": "http://127.0.0.1:9"})
    monkeypatch.setattr(pain_points_task, "get_settings", lambda: broken)

    with pytest.raises(OllamaError):
        pain_points_task.extract_pain_points(conversation_id, logged_in_user.id)
    assert _pain_points_of(auth_client, conversation_id) == []


# ======================================================== 要約からの連携（PAIN-12・PAIN-13）


@pytest.fixture
def summary_worker(
    db_session: Session, job_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """要約のジョブを、テストの DB・テスト用の Redis（DB 15）・決まった要約で動かす。

    get_settings を差し替える理由:
        要約のジョブは自分で get_settings() を呼び、その redis_url に抽出のジョブを積む。
        差し替えないと、開発用の Redis（DB 0）に積んでしまう。
    """

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(summarize_task, "SessionLocal", session_factory)
    monkeypatch.setattr(summarize_task, "get_settings", lambda: job_settings)
    monkeypatch.setattr(
        summarize_task,
        "summarize_transcript",
        lambda transcript, *, settings=None: SUMMARY,
    )


def _pain_point_jobs(settings: Settings) -> list[Any]:
    """キューに積まれた抽出のジョブだけを取り出す。"""
    return [
        job
        for job in get_queue(settings).get_jobs()
        if job.func_name == "app.workers.tasks.pain_points.extract_pain_points"
    ]


def test_summary_job_enqueues_the_pain_points_job(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    job_settings: Settings,
    summary_worker: None,
) -> None:
    """要約を積んだ人の user_id で、抽出のジョブを積むこと（PAIN-12・PAIN-13、T-09）。

    積んだ人を引き継がないと、GET /jobs/{id} で誰も結果を見られない（JOB-03）。
    """
    conversation_id = _create_conversation(
        auth_client, _create_card(auth_client), transcript="在庫管理が手作業だそうです。"
    )

    summarize_task.summarize_conversation(conversation_id, logged_in_user.id)

    jobs = _pain_point_jobs(job_settings)
    assert len(jobs) == 1
    # 第 3 引数は工程の試行番号（#70。PROC-13）。ジョブは自分の番号を持って動き、
    # 行の番号と違えば状態を書き換えない（古い試行が新しい状態を上書きしない）
    assert jobs[0].args == (conversation_id, logged_in_user.id, 1)
    assert jobs[0].meta["user_id"] == logged_in_user.id


def test_summary_job_does_not_enqueue_when_not_saved(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    job_settings: Settings,
    summary_worker: None,
) -> None:
    """要約を保存しなかったときは、抽出のジョブを積まないこと（PAIN-12、T-10）。

    手で書かれた要約を残した（SUM-15）ときに抜き出し直すのは、
    「要約を手で直しても抜き出し直さない」（仕様 §1.2）の範囲を超える。
    """
    conversation_id = _create_conversation(
        auth_client,
        _create_card(auth_client),
        transcript="在庫管理が手作業だそうです。",
        summary="- 手で書いた要約",
    )

    summarize_task.summarize_conversation(conversation_id, logged_in_user.id)

    assert _pain_point_jobs(job_settings) == []


def test_summary_job_enqueues_the_pain_points_job_when_classify_cannot_be_enqueued(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    job_settings: Settings,
    summary_worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """推定のジョブを積めなくても、抽出のジョブは積むこと（SUM-25）。

    片方の失敗でもう片方まで積まないと、積み直す手間が増えるだけになる。
    """
    real_enqueue = summarize_task.enqueue

    def enqueue_failing_for_classify(func: Any, *args: Any, **kwargs: Any) -> Any:
        if func is summarize_task.classify_conversation:
            raise RedisError("推定だけ積めない")
        return real_enqueue(func, *args, **kwargs)

    monkeypatch.setattr(summarize_task, "enqueue", enqueue_failing_for_classify)
    conversation_id = _create_conversation(
        auth_client, _create_card(auth_client), transcript="在庫管理が手作業だそうです。"
    )

    result = summarize_task.summarize_conversation(conversation_id, logged_in_user.id)

    assert len(_pain_point_jobs(job_settings)) == 1
    assert result.endswith("（推定のジョブは積めませんでした）")
