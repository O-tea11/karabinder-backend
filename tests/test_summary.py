"""文字起こしの要約（Issue #26）のテスト。

仕様書 docs/specs/summary.md §7 の受け入れ条件に対応する。

本物の LLM を呼ばない理由（SUM-21）:
    モデルは数 GB あり、CPU では 1 回の生成に数十秒〜数分かかる。
    CI で毎回動かすものではない。また、生成される文章は毎回少しずつ違うので、
    「何が返るか」を確かめるテストにならない。

    そこで、確かめたいことを 2 つに分ける。
        (1) LLM を呼ぶ部分 … app/core/summarize.py に閉じている。
            ここは差し替える（本物で動くことは手で 1 回確かめる。SUM-23）
        (2) 前後のつなぎ（文字起こしを読む → 要約する → summary に保存する）と、
            出力の整え方 … ここを本物の DB・Redis で確かめる

    出力の整え方（SUM-09・SUM-10）は LLM を必要としないので、
    関数だけを直接呼んで確かめる（SUM-22）。
"""

import random
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core import summarize as summarize_core
from app.core.config import Settings
from app.core.ollama import OllamaError
from app.core.summarize import (
    ELLIPSIS,
    MAX_BULLETS,
    extract_bullets,
    split_into_chunks,
    summarize_transcript,
    trim_transcript,
)
from app.models.conversation import Conversation
from app.workers.queue import get_queue
from app.workers.tasks import classify as classify_task
from app.workers.tasks import summarize as summarize_task
from tests.auth_helpers import LoggedInUser

MET_AT = "2026-12-08T10:30:00+09:00"
TRANSCRIPT = "在庫管理のやり方を見直したいとのことでした。来週、見積もりをお送りします。"
FAKE_SUMMARY = (
    "- 相手の課題: 在庫管理のやり方を見直したい\n- 次にすること: 来週までに見積もりを送る"
)


@pytest.fixture
def worker_session(
    db_session: Session, job_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ジョブが開く DB セッションを、テストのセッションに差し替える。

    理由は tests/test_transcription.py の同名のフィクスチャと同じ
    （worker は FastAPI の依存関係ではなく SessionLocal で自分でセッションを開くので、
    コミットしていないテストのデータが見えない）。
    """

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(summarize_task, "SessionLocal", session_factory)
    # 要約を保存すると、ジョブは課題の抽出のジョブを積む（docs/specs/pain-points.md PAIN-12）。
    # 自分で get_settings() を呼ぶので、差し替えないと開発用の Redis（DB 0）に積んでしまう
    monkeypatch.setattr(summarize_task, "get_settings", lambda: job_settings)


@pytest.fixture
def fake_summarizer(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """要約の生成を、決まった文字列を返すものに差し替える（SUM-21）。

    差し替える先を app.workers.tasks.summarize.summarize_transcript にしている理由:
        `from app.core.summarize import summarize_transcript` で取り込んだ名前は、
        取り込んだ側（このジョブのモジュール）に束縛される。
        app.core.summarize の側を差し替えても、ジョブは古い参照を呼び続ける。

    返り値には、渡された文字起こしを記録する。
    ジョブが「DB から読んだ文字起こしを渡している」ことを確かめるために使う。
    """
    received: list[str] = []

    def fake(transcript: str, *, settings: Settings | None = None) -> str:
        received.append(transcript)
        return FAKE_SUMMARY

    monkeypatch.setattr(summarize_task, "summarize_transcript", fake)
    return received


def _create_conversation(client: TestClient, **extra: object) -> int:
    card = client.post("/cards", json={"name": "山田太郎"})
    assert card.status_code == 201, card.text
    created = client.post(
        f"/cards/{card.json()['id']}/conversations", json={"met_at": MET_AT, **extra}
    )
    assert created.status_code == 201, created.text
    conversation_id: int = created.json()["id"]
    return conversation_id


# ================================================================ 出力の整え方（LLM 不要）


def test_extract_bullets_drops_the_preamble_and_extra_lines() -> None:
    """前置きと 6 行目以降を捨て、箇条書きだけを残すこと（SUM-09、T-08）。

    小さいモデルは指示に完全には従わない。
    「以下が要約です」を付けたり、6 行以上書いたり、「・」で始めたりする。
    """
    output = """以下が要約です。

- 1 行目
・2 行目
* 3 行目
- 4 行目
- 5 行目
- 6 行目（上限を超える）

以上です。"""

    result = extract_bullets(output)

    lines = result.splitlines()
    assert len(lines) == MAX_BULLETS
    assert lines[0] == "- 1 行目"
    # 「・」「*」で始まる行も箇条書きとして扱い、"- " に揃える
    assert lines[1] == "- 2 行目"
    assert lines[2] == "- 3 行目"
    assert "以下が要約です。" not in result
    assert "6 行目" not in result


def test_extract_bullets_falls_back_when_there_is_no_bullet() -> None:
    """箇条書きが 1 行も無い出力でも、空にならないこと（SUM-09、T-09）。

    整形できないからといって空にすると、
    「要約が無い」のか「整形に失敗した」のかを後から区別できない。
    """
    output = "在庫管理の見直しについて話した。\n\n来週、見積もりを送る。"

    result = extract_bullets(output)

    assert result == "在庫管理の見直しについて話した。\n来週、見積もりを送る。"


def test_trim_transcript_keeps_both_ends() -> None:
    """長い文字起こしは中間を省き、先頭と末尾を残すこと（SUM-10、T-10）。

    商談では、相手の課題は前半に、次にすることは後半に出やすい。
    """
    transcript = "あ" * 500 + "い" * 500 + "う" * 500

    result = trim_transcript(transcript, 300)

    assert ELLIPSIS in result
    assert result.startswith("あ")
    assert result.endswith("う")
    # 省いた印の分を除くと、指定した長さに収まっている
    assert len(result) - len(ELLIPSIS) == 300


def test_trim_transcript_keeps_short_text_as_is() -> None:
    """上限に収まる文字起こしは、そのまま渡すこと（SUM-10）。"""
    assert trim_transcript(TRANSCRIPT, 4000) == TRANSCRIPT


def test_split_into_chunks_cuts_at_sentence_ends() -> None:
    """文の区切りで分け、元の文章を失わないこと（SUM-10、T-12）。

    文字数だけで機械的に切ると、文の途中で切れて意味が変わる
    （「見積もりは出せません」→「見積もりは出せ」＋「ません」）。
    """
    text = "".join(f"これは{i}番目の文です。" for i in range(20))

    chunks = split_into_chunks(text, 60)

    assert len(chunks) > 1, "分割されていない"
    assert "".join(chunks) == text, "元の文章が失われている"
    for chunk in chunks:
        assert chunk.endswith("。"), f"文の途中で切れている: {chunk[-20:]}"


def test_split_into_chunks_divides_evenly() -> None:
    """かたまりの大きさが偏らないこと（SUM-10、T-15）。

    なぜ要るか（実機で分かった）:
        先頭から上限ぶんずつ詰めると、最後のかたまりだけが極端に小さくなる
        （3,442 文字なら 2,500 + 942）。小さいかたまりから出てくる要点は
        分量も少なく、まとめの段で前半の要点に埋もれて落ちた。
    """
    text = "".join(f"これは{i}番目の文です。" for i in range(300))

    chunks = split_into_chunks(text, 2500)

    assert len(chunks) == 2
    assert max(len(c) for c in chunks) - min(len(c) for c in chunks) < 100, (
        f"大きさが偏っている: {[len(c) for c in chunks]}"
    )
    # 上限は超えない
    assert all(len(c) <= 2500 for c in chunks)


def test_split_into_chunks_keeps_short_text_as_one() -> None:
    """上限に収まる文字起こしは分割しないこと（余計な往復を増やさない）。"""
    assert split_into_chunks(TRANSCRIPT, 4000) == [TRANSCRIPT]


def test_split_into_chunks_does_not_leave_a_small_tail() -> None:
    """文の長さがばらついても、極端に小さいかたまりを作らないこと（SUM-10、T-16）。

    なぜ要るか（セルフレビューで見つけた）:
        等分にしたつもりでも、「目安を超えないように詰める」実装では
        各かたまりが目安よりわずかに小さくなり、その端数が積もって
        最後に極小のかたまりができていた（5,000 文字が 2,481 + 2,406 + 113）。
        文の長さが揃っているテストでは起きず、ばらつきを入れて初めて出た。

    乱数の種を固定する理由:
        落ちたときに同じ入力で再現できるようにするため。
    """
    random.seed(7)

    for total_chars in (3400, 4933, 5000, 7600, 9000, 10100, 12000):
        sentences: list[str] = []
        length = 0
        while length < total_chars:
            sentence = "あ" * random.randint(5, 180) + "。"
            sentences.append(sentence)
            length += len(sentence)
        text = "".join(sentences)

        chunks = split_into_chunks(text, 2500)
        sizes = [len(chunk) for chunk in chunks]

        assert "".join(chunks) == text, f"本文が失われた: {sizes}"
        assert max(sizes) <= 2500, f"上限を超えた: {sizes}"
        if len(chunks) > 1:
            assert min(sizes) >= max(sizes) * 0.5, f"極端に小さいかたまりがある: {sizes}"


def test_split_into_chunks_cuts_a_long_sentence_without_punctuation() -> None:
    """句点が無いまま長くなった文も、上限で切ること（SUM-10）。

    話し言葉の文字起こしでは、句点が入らないまま長く続くことがある。
    そこで止まると、1 回に渡す量を抑えられない。
    """
    text = "あ" * 300

    chunks = split_into_chunks(text, 100)

    assert len(chunks) >= 3, f"上限で切れていない: {[len(c) for c in chunks]}"
    assert all(len(chunk) <= 100 for chunk in chunks)
    assert "".join(chunks) == text


def test_summarize_transcript_summarizes_each_chunk_then_combines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """長い文字起こしは、部分ごとに要約してからまとめること（SUM-10、T-13）。

    なぜこの形にしたか（実機で分かった）:
        3,400 文字ほどを一度に渡したところ、小さいモデルは冒頭の数行ぶんしか
        要約しなかった。1 回に渡す量を減らし、部分ごとの要点を
        まとめ直すことで、会話全体が要約に入る。

    ここでは LLM を呼ばず、問い合わせの回数と渡した内容だけを確かめる。
    """
    prompts: list[str] = []

    def fake_chat(prompt: str, settings: Settings, *, num_ctx: int) -> str:
        prompts.append(prompt)
        return "- 要点\n- もう 1 つの要点"

    monkeypatch.setattr(summarize_core, "chat", fake_chat)
    # 1 かたまり 2500 文字なので、7500 文字なら 3 つに分かれる
    transcript = "".join(f"これは{i}番目の文です。" for i in range(700))
    settings = Settings(summary_max_input_chars=20000, storage_secret_key="x" * 32)

    summary = summarize_core.summarize_transcript(transcript, settings=settings)

    chunks = split_into_chunks(transcript, summarize_core._CHUNK_CHARS)
    # 部分ごとに 1 回 + まとめで 1 回
    assert len(prompts) == len(chunks) + 1
    # 部分の問い合わせには、その部分の文字起こしが入っている
    assert chunks[0][:40] in prompts[0]
    assert chunks[-1][:40] in prompts[-2]
    # まとめの問い合わせには、部分ごとの要点が入っていて、文字起こしは入っていない
    assert "部分ごとに書き出した要点" in prompts[-1]
    assert chunks[0][:40] not in prompts[-1]
    assert summary.startswith("- ")


def test_summarize_transcript_uses_a_single_call_for_short_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """短い文字起こしは 1 回の問い合わせで済ませること（SUM-10）。"""
    prompts: list[str] = []

    def fake_chat(prompt: str, settings: Settings, *, num_ctx: int) -> str:
        prompts.append(prompt)
        return "- 要点"

    monkeypatch.setattr(summarize_core, "chat", fake_chat)
    settings = Settings(storage_secret_key="x" * 32)

    summarize_core.summarize_transcript(TRANSCRIPT, settings=settings)

    assert len(prompts) == 1
    assert TRANSCRIPT in prompts[0]


# ================================================================ ジョブ本体


def test_job_saves_summary(
    auth_client: TestClient,
    db_session: Session,
    worker_session: None,
    fake_summarizer: list[str],
    logged_in_user: LoggedInUser,
) -> None:
    """ジョブが文字起こしを読み、要約を summary に保存すること（SUM-02、T-01）。"""
    conversation_id = _create_conversation(auth_client, transcript=TRANSCRIPT)

    result = summarize_task.summarize_conversation(conversation_id, logged_in_user.id)

    assert "文字" in result
    assert fake_summarizer == [TRANSCRIPT], "DB から読んだ文字起こしが渡されていない"

    db_session.expire_all()
    conversation = db_session.get(Conversation, conversation_id)
    assert conversation is not None
    assert conversation.summary == FAKE_SUMMARY


def test_job_result_does_not_contain_the_summary(
    auth_client: TestClient,
    worker_session: None,
    fake_summarizer: list[str],
    logged_in_user: LoggedInUser,
) -> None:
    """ジョブの戻り値に要約の本文を含めないこと（SUM-14、T-02）。

    戻り値は Redis に結果として残るため、会話の内容を置く場所を増やさない。
    """
    conversation_id = _create_conversation(auth_client, transcript=TRANSCRIPT)

    result = summarize_task.summarize_conversation(conversation_id, logged_in_user.id)

    assert FAKE_SUMMARY not in result


def test_job_does_nothing_for_missing_conversation(
    worker_session: None, fake_summarizer: list[str]
) -> None:
    """会話記録が無い場合は、何もせずに終わること（SUM-17、T-03）。"""
    result = summarize_task.summarize_conversation(999999, 1)

    assert result == "会話記録が見つかりません"
    assert fake_summarizer == []


def test_job_does_nothing_without_transcript(
    auth_client: TestClient,
    worker_session: None,
    fake_summarizer: list[str],
    logged_in_user: LoggedInUser,
) -> None:
    """文字起こしが無い場合も、何もせずに終わること（SUM-17、T-03）。"""
    conversation_id = _create_conversation(auth_client)

    result = summarize_task.summarize_conversation(conversation_id, logged_in_user.id)

    assert result == "文字起こしがありません"
    assert fake_summarizer == []


def test_job_does_not_overwrite_a_written_summary(
    auth_client: TestClient,
    db_session: Session,
    worker_session: None,
    fake_summarizer: list[str],
    logged_in_user: LoggedInUser,
) -> None:
    """生成の最中に手で書かれた summary を上書きしないこと（SUM-15、T-06）。

    summary は PATCH /conversations/{id} で編集できる項目で、
    CPU での生成には数十秒〜数分かかる。無条件に代入すると、
    その間に書かれた内容が警告も履歴もなく消える（#25 のセルフレビューと同じ形）。
    """
    conversation_id = _create_conversation(auth_client, transcript=TRANSCRIPT)
    written = "手で書いた要約（消えてはいけない）"
    edited = auth_client.patch(f"/conversations/{conversation_id}", json={"summary": written})
    assert edited.status_code == 200, edited.text

    result = summarize_task.summarize_conversation(conversation_id, logged_in_user.id)

    assert "保存しません" in result
    db_session.expire_all()
    conversation = db_session.get(Conversation, conversation_id)
    assert conversation is not None
    assert conversation.summary == written


def test_job_fails_when_ollama_is_unreachable(
    auth_client: TestClient,
    worker_session: None,
    monkeypatch: pytest.MonkeyPatch,
    logged_in_user: LoggedInUser,
) -> None:
    """Ollama に接続できないときは、ジョブを失敗させること（SUM-18、T-11）。

    黙って空の要約を保存すると、「要約できなかった」ことに気づけない。
    失敗（failed）にしておけば、Ollama を起動してから積み直せる。

    ここだけは本物の HTTP を試す（差し替えない）。
    繋がらないことを確かめたいので、何も待ち受けていないポートに向ける。
    """
    conversation_id = _create_conversation(auth_client, transcript=TRANSCRIPT)
    broken = Settings(ollama_url="http://127.0.0.1:9", storage_secret_key="x" * 32)
    monkeypatch.setattr(summarize_task, "get_settings", lambda: broken)

    with pytest.raises(OllamaError, match="接続できません"):
        summarize_task.summarize_conversation(conversation_id, logged_in_user.id)


def test_summarize_transcript_reports_an_unreachable_ollama() -> None:
    """要約の層が、繋がらないことを OllamaError に変えること（SUM-18）。

    httpx の例外をそのまま外に出すと、呼ぶ側が httpx を知る必要が出てくる。
    """
    broken = Settings(ollama_url="http://127.0.0.1:9", storage_secret_key="x" * 32)

    with pytest.raises(OllamaError, match=r"127\.0\.0\.1:9"):
        summarize_transcript(TRANSCRIPT, settings=broken)


# ================================================================ 推定への連携


def test_job_enqueues_the_classify_job(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    job_settings: Settings,
    worker_session: None,
    fake_summarizer: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """要約を保存したら、タグと業界の推定のジョブを積むこと。

    docs/specs/auto-tagging.md の ATG-03・T-09。

    なぜ要るか（セルフレビューで気づいた）:
        仕様（T-09）に書いたのにテストが無かった。
        文字起こし → 要約の連携は tests/test_transcription.py で確かめているのに、
        要約 → 推定の連携だけが抜けていた。
    """
    conversation_id = _create_conversation(auth_client, transcript=TRANSCRIPT)
    # ジョブは自分で設定を読む（worker には依存関係が無い）。
    # テスト用の Redis（DB 15）に積ませるため、ここで差し替える
    monkeypatch.setattr(summarize_task, "get_settings", lambda: job_settings)

    summarize_task.summarize_conversation(conversation_id, logged_in_user.id)

    jobs = [
        job
        for job in get_queue(job_settings).get_jobs()
        if job.func_name == "app.workers.tasks.classify.classify_conversation"
    ]
    assert len(jobs) == 1
    job = jobs[0]
    # 第 3 引数は工程の試行番号（#70。PROC-13）。ジョブは自分の番号を持って動き、
    # 行の番号と違えば状態を書き換えない（古い試行が新しい状態を上書きしない）
    assert job.args == (conversation_id, logged_in_user.id, 1)
    # 積んだ人を引き継ぐ（JOB-03。これが無いと誰も結果を見られない）
    assert job.meta["user_id"] == logged_in_user.id
    assert job.timeout == classify_task.CLASSIFY_TIMEOUT_SECONDS


# ================================================================ 録音からの連携


def test_upload_clears_the_previous_summary(
    auth_client: TestClient, audio_storage: Settings
) -> None:
    """録音を録り直すと、前の要約が消えること（SUM-16、T-07）。

    前の要約は前の録音の文字起こしから作ったものなので、残すと画面に古い内容が出る。
    ここで空に戻すことで、ジョブの「空のときだけ保存する」（SUM-15）が録り直しでも働く。
    """
    conversation_id = _create_conversation(auth_client, transcript=TRANSCRIPT, summary="前の要約")

    response = auth_client.post(
        f"/conversations/{conversation_id}/audio",
        files={"file": ("recording.bin", b"\x00\x00\x00\x20ftypM4A dummy", "audio/mp4")},
    )

    assert response.status_code == 200, response.text
    assert response.json()["summary"] is None
