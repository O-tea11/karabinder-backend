"""文字起こし（Issue #25）のテスト。

仕様書 docs/specs/transcription.md §6 の受け入れ条件に対応する。

faster-whisper の本物のモデルを使わない理由:
    モデルは 1.5 GB ほどあり、初回はダウンロードが走る。
    テストで毎回使うと、CI の時間とディスクを大きく使う。
    また、ダミー音声（無音や短い雑音）を本物のモデルに通しても
    返る文字は不定で、「何が返るか」を確かめるテストにならない。

    そこで、確かめたいことを 2 つに分ける。
        (1) 音声を文字にする部分 … app/core/transcription.py に閉じている。
            本物のモデルが必要なので、ここでは差し替える
        (2) 前後のつなぎ（録音を取り出す → 文字にする → transcript に保存する）
            … ジョブの本体。ここを本物の DB・ストレージで確かめる

    (1) を差し替えるのは「DB やストレージをモックしない」という約束
    （AGENTS.md）と矛盾しない。約束の意図は「SQL や通信の間違いを
    テストで見逃さない」ことで、数 GB の機械学習モデルは対象が違う。
    本物のモデルで動くことは、手元で 1 回確かめて PR に結果を書く。
"""

import wave
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from rq import SimpleWorker
from sqlalchemy.orm import Session

from app.api.deps import get_job_queue
from app.core.config import Settings
from app.models.conversation import Conversation
from app.workers import queue as queue_module
from app.workers.queue import get_queue, get_redis
from app.workers.tasks import summarize as summarize_task
from app.workers.tasks import transcribe as transcribe_task
from tests.auth_helpers import LoggedInUser

# 先頭のバイト列だけが本物で、後ろはダミー（実際の録音はリポジトリに入れない）
M4A = b"\x00\x00\x00\x20ftypM4A " + b"\x00\x00\x00\x00M4A mp42isom" + b"dummy-m4a-body"
MET_AT = "2026-12-08T10:30:00+09:00"

FAKE_TRANSCRIPT = "本日はありがとうございました。在庫管理の仕組みを探しているとのことでした。"


@pytest.fixture
def worker_session(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """ジョブが開く DB セッションを、テストのセッションに差し替える。

    なぜ必要か（最初これを書かずに書いたテストが落ちた）:
        ジョブは worker から呼ばれるので、FastAPI の依存関係ではなく
        SessionLocal で自分でセッションを開く（本番ではそれが正しい）。
        しかしテストは、巻き戻し用の 1 つのトランザクションの中で
        データを作っている。コミットされていないので、
        別の接続（＝ジョブが開いたセッション）からは見えない。

        結果、ジョブは「会話記録が見つかりません」と言って何もせずに終わる。
        テストは通るのに（例外は出ないので）、確かめたいことを
        何も確かめていない状態になる。

    差し替えで何が起きるか:
        ジョブがテストと同じセッション（＝同じトランザクション）を使うので、
        テストが作ったデータが見える。ジョブの中の commit は
        SAVEPOINT の解放になり、テストの終わりに巻き戻る。

    閉じない理由:
        ジョブは `with SessionLocal() as db:` と書くので、
        ブロックを抜けるときにセッションを閉じる。本物のセッションを
        渡すと、そこでテストのセッションが閉じてしまい、
        後続の確認（db_session.get など）ができなくなる。
    """

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(transcribe_task, "SessionLocal", session_factory)


@pytest.fixture
def worker_settings(
    audio_storage: Settings, job_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> Settings:
    """ジョブが使う設定を、テスト用のバケットと Redis（DB 15）に向ける。

    なぜ必要か（これを書かずに CI で落ちた）:
        route は依存関係（get_storage_settings・get_job_queue）で設定を受け取るので、
        テストでは dependency_overrides でテスト用の場所に向く。
        一方ジョブには依存関係が無く、自分で get_settings() を呼ぶ。
        差し替えないと、API は karabinder-test に置き、ジョブは開発用の
        karabinder を探すことになり、ObjectNotFoundError で落ちる。

        手元ではストレージに繋がらずこのテスト自体が実行できなかったため、
        CI（RustFS あり）で初めて分かった。

    Redis も向けている理由:
        文字起こしのジョブは、保存できたら要約のジョブを積む（TRN-19）。
        設定をそのままにすると、テストが開発用の Redis（DB 0）に積んでしまう。

    worker_session と対になっている:
        worker_session は DB、こちらはストレージと Redis。
        どちらも「worker には FastAPI の依存関係が無い」ことへの対応。
    """
    settings = audio_storage.model_copy(update={"redis_url": job_settings.redis_url})
    monkeypatch.setattr(transcribe_task, "get_settings", lambda: settings)
    return settings


@pytest.fixture
def fake_transcriber(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """文字起こしの処理を、決まった文字列を返すものに差し替える。

    差し替える先を app.workers.tasks.transcribe._transcribe にしている理由:
        ジョブは faster-whisper を関数の中で import する（API のプロセスに
        機械学習のライブラリを読み込ませないため）。
        関数の中の import は属性として見えないので、
        app.core.transcription の側を差し替えることができない。
        そのため、ジョブ側に「呼ぶだけの関数」を 1 つ置いて、そこを差し替える。

    返り値には、渡されたファイルのパスを記録する。
    ジョブが「ストレージから取り出した音声を、ファイルにして渡している」ことを
    確かめるために使う。
    """
    received: list[Path] = []

    def fake_transcribe_audio(path: Path, *, settings: Settings | None = None) -> str:
        received.append(path)
        assert path.exists(), "渡されたファイルが存在しない"
        assert path.read_bytes() == M4A, "渡されたファイルの中身が録音と違う"
        return FAKE_TRANSCRIPT

    def fake(path: Path) -> str:
        return fake_transcribe_audio(path)

    monkeypatch.setattr(transcribe_task, "_transcribe", fake)
    return received


@pytest.fixture
def audio_queue(client: TestClient, job_settings: Settings) -> Any:
    """アップロードの API が使うキューを、テスト用の Redis（DB 15）に差し替える。

    JOB-12 のとおり route はキューを依存関係で受け取るので、
    dependency_overrides で差し替えられる。
    これをしないと、テストが開発用の Redis（DB 0）にジョブを積む。
    """
    queue = get_queue(job_settings)
    client.app.dependency_overrides[get_job_queue] = lambda: queue  # type: ignore[attr-defined]
    try:
        yield queue
    finally:
        client.app.dependency_overrides.pop(get_job_queue)  # type: ignore[attr-defined]


def _create_conversation(client: TestClient) -> int:
    card = client.post("/cards", json={"name": "山田太郎"})
    assert card.status_code == 201, card.text
    created = client.post(f"/cards/{card.json()['id']}/conversations", json={"met_at": MET_AT})
    assert created.status_code == 201, created.text
    conversation_id: int = created.json()["id"]
    return conversation_id


def _upload(client: TestClient, conversation_id: int, data: bytes = M4A) -> Any:
    return client.post(
        f"/conversations/{conversation_id}/audio",
        files={"file": ("recording.bin", data, "application/octet-stream")},
    )


# ================================================================ ジョブ本体


def test_job_saves_transcript(
    logged_in_user: LoggedInUser,
    auth_client: TestClient,
    worker_settings: Settings,
    db_session: Session,
    worker_session: None,
    fake_transcriber: list[Path],
) -> None:
    """ジョブが録音を取り出し、文字起こしを transcript に保存すること。

    ストレージと DB は本物を使う（録音を実際に置いてから実行する）。
    """
    conversation_id = _create_conversation(auth_client)
    assert _upload(auth_client, conversation_id).status_code == 200

    result = transcribe_task.transcribe_conversation(conversation_id, logged_in_user.id)

    assert "文字" in result
    assert len(fake_transcriber) == 1, "文字起こしが呼ばれていない"

    db_session.expire_all()
    conversation = db_session.get(Conversation, conversation_id)
    assert conversation is not None
    assert conversation.transcript == FAKE_TRANSCRIPT


def test_job_result_does_not_contain_the_transcript(
    logged_in_user: LoggedInUser,
    auth_client: TestClient,
    worker_settings: Settings,
    worker_session: None,
    fake_transcriber: list[Path],
) -> None:
    """ジョブの戻り値に文字起こしの本文を含めないこと（JOB-11）。

    戻り値は Redis に結果として残る。本文を返すと、
    会話の内容が DB 以外の場所にも置かれることになる。
    """
    conversation_id = _create_conversation(auth_client)
    _upload(auth_client, conversation_id)

    result = transcribe_task.transcribe_conversation(conversation_id, logged_in_user.id)

    assert FAKE_TRANSCRIPT not in result


def test_job_does_nothing_for_missing_conversation(
    worker_session: None, fake_transcriber: list[Path]
) -> None:
    """会話記録が無い場合は、何もせずに終わること（失敗にしない）。

    アップロードの直後に会話記録が削除された場合などに起こりうる。
    やり直しても結果は変わらないので、失敗として扱う意味がない。
    """
    result = transcribe_task.transcribe_conversation(999999, 1)

    assert result == "会話記録が見つかりません"
    assert fake_transcriber == []


def test_job_does_nothing_without_audio(
    logged_in_user: LoggedInUser,
    auth_client: TestClient,
    worker_session: None,
    fake_transcriber: list[Path],
) -> None:
    """録音が無い場合も、何もせずに終わること。"""
    conversation_id = _create_conversation(auth_client)

    result = transcribe_task.transcribe_conversation(conversation_id, logged_in_user.id)

    assert result == "録音がありません"
    assert fake_transcriber == []


def test_job_removes_the_temporary_file(
    logged_in_user: LoggedInUser,
    auth_client: TestClient,
    worker_settings: Settings,
    worker_session: None,
    fake_transcriber: list[Path],
) -> None:
    """処理が終わったら一時ファイルを残さないこと（TRN-08）。

    録音は第三者の声を含むので、worker のディスクに置いたままにしない。
    """
    conversation_id = _create_conversation(auth_client)
    _upload(auth_client, conversation_id)

    transcribe_task.transcribe_conversation(conversation_id, logged_in_user.id)

    assert len(fake_transcriber) == 1
    assert not fake_transcriber[0].exists(), "一時ファイルが残っている"


# ================================================================ アップロードからの連携


def test_upload_enqueues_the_job(
    logged_in_user: LoggedInUser, auth_client: TestClient, audio_storage: Settings, audio_queue: Any
) -> None:
    """アップロードすると文字起こしのジョブが積まれること（TRN-02）。"""
    conversation_id = _create_conversation(auth_client)

    assert _upload(auth_client, conversation_id).status_code == 200

    jobs = audio_queue.get_jobs()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.func_name == "app.workers.tasks.transcribe.transcribe_conversation"
    # 第 3 引数は工程の試行番号（#70。PROC-13）。ジョブは自分の番号を持って動き、
    # 行の番号と違えば状態を書き換えない（古い試行が新しい状態を上書きしない）
    assert job.args == (conversation_id, logged_in_user.id, 1)
    # 積んだ本人だけが GET /jobs/{id} で見られるようにする（JOB-03）
    assert job.meta["user_id"] is not None
    # 文字起こしは既定の 10 分では足りないので、長い上限を渡している（TRN-07）
    assert job.timeout == transcribe_task.TRANSCRIBE_TIMEOUT_SECONDS
    assert job.timeout > queue_module.JOB_TIMEOUT_SECONDS


def test_worker_runs_the_enqueued_job(
    logged_in_user: LoggedInUser,
    auth_client: TestClient,
    worker_settings: Settings,
    audio_queue: Any,
    job_settings: Settings,
    db_session: Session,
    worker_session: None,
    fake_transcriber: list[Path],
) -> None:
    """積まれたジョブを worker が実行すると、transcript が保存されること。

    アップロード → ジョブ → worker → DB までを一度に通す。
    """
    conversation_id = _create_conversation(auth_client)
    _upload(auth_client, conversation_id)

    SimpleWorker([audio_queue], connection=get_redis(job_settings)).work(burst=True)

    db_session.expire_all()
    conversation = db_session.get(Conversation, conversation_id)
    assert conversation is not None
    assert conversation.transcript == FAKE_TRANSCRIPT


def test_upload_returns_503_when_the_queue_is_unreachable(
    auth_client: TestClient, audio_storage: Settings
) -> None:
    """キューに接続できないときは 503 を返すこと（TRN-03）。

    録音は保存されたのに文字起こしが行われない状態を、
    200 で返して隠さない。キーは会話記録ごとに決まっているので、
    同じ録音を送り直せば上書きして積み直せる。
    """
    conversation_id = _create_conversation(auth_client)
    broken = get_queue(Settings(redis_url="redis://127.0.0.1:9/15", storage_secret_key="x" * 32))
    auth_client.app.dependency_overrides[get_job_queue] = lambda: broken  # type: ignore[attr-defined]
    try:
        response = _upload(auth_client, conversation_id)
    finally:
        auth_client.app.dependency_overrides.pop(get_job_queue)  # type: ignore[attr-defined]

    assert response.status_code == 503
    assert response.json() == {"detail": "文字起こしの受け付けに失敗しました（送り直してください）"}


# ================================================================ 手で直した内容を消さない


def test_upload_clears_the_previous_transcript(
    auth_client: TestClient, audio_storage: Settings
) -> None:
    """録音を録り直すと、前の文字起こしが消えること（TRN-18）。

    前の文字起こしは前の録音の内容なので、残すと画面に古い内容が出たままになる。
    ここで空に戻すことで、ジョブの「空のときだけ保存する」（TRN-17）が
    録り直しでも働く。
    """
    conversation_id = _create_conversation(auth_client)
    edited = auth_client.patch(
        f"/conversations/{conversation_id}", json={"transcript": "前の録音の文字起こし"}
    )
    assert edited.status_code == 200, edited.text

    response = _upload(auth_client, conversation_id)

    assert response.status_code == 200, response.text
    assert response.json()["transcript"] is None


def test_job_does_not_overwrite_an_edited_transcript(
    logged_in_user: LoggedInUser,
    auth_client: TestClient,
    worker_settings: Settings,
    db_session: Session,
    worker_session: None,
    fake_transcriber: list[Path],
) -> None:
    """文字起こしの最中に手で直された内容を、ジョブが上書きしないこと（TRN-17）。

    なぜ要るか（セルフレビューで見つかった）:
        transcript は PATCH /conversations/{id} で編集できる項目で、
        文字起こしは 10 分の録音で 4 分ほどかかる。
        無条件に代入すると、その数分の間に利用者が入れた内容が、
        警告も履歴もなく消える。

    文字起こしの処理自体は走る（保存の直前で止める）ので、
    fake_transcriber は呼ばれている。
    """
    conversation_id = _create_conversation(auth_client)
    _upload(auth_client, conversation_id)
    edited_text = "手で直した内容（消えてはいけない）"
    edited = auth_client.patch(
        f"/conversations/{conversation_id}", json={"transcript": edited_text}
    )
    assert edited.status_code == 200, edited.text

    result = transcribe_task.transcribe_conversation(conversation_id, logged_in_user.id)

    assert "保存しません" in result
    assert len(fake_transcriber) == 1
    db_session.expire_all()
    conversation = db_session.get(Conversation, conversation_id)
    assert conversation is not None
    assert conversation.transcript == edited_text


# ================================================================ 要約への連携


def _summary_jobs(queue: Any) -> list[Any]:
    """キューに積まれた要約のジョブだけを取り出す（文字起こしのジョブと混ざるため）。"""
    return [
        job
        for job in queue.get_jobs()
        if job.func_name == "app.workers.tasks.summarize.summarize_conversation"
    ]


def test_job_enqueues_the_summary_job(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    worker_settings: Settings,
    job_settings: Settings,
    worker_session: None,
    fake_transcriber: list[Path],
) -> None:
    """文字起こしを保存したら、要約のジョブを積むこと（TRN-19、docs/specs/summary.md SUM-12）。

    アップロードの時点では積まない。要約の材料は文字起こしなので、
    それが保存できたときにだけ積む。
    """
    conversation_id = _create_conversation(auth_client)
    _upload(auth_client, conversation_id)

    transcribe_task.transcribe_conversation(conversation_id, logged_in_user.id)

    jobs = _summary_jobs(get_queue(job_settings))
    assert len(jobs) == 1
    job = jobs[0]
    # 第 3 引数は工程の試行番号（#70。PROC-13）。ジョブは自分の番号を持って動き、
    # 行の番号と違えば状態を書き換えない（古い試行が新しい状態を上書きしない）
    assert job.args == (conversation_id, logged_in_user.id, 1)
    # 文字起こしのジョブを積んだ人を引き継ぐ（JOB-03。これが無いと誰も結果を見られない）
    assert job.meta["user_id"] == logged_in_user.id
    assert job.timeout == summarize_task.SUMMARIZE_TIMEOUT_SECONDS


def test_job_does_not_enqueue_the_summary_job_when_nothing_was_saved(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    worker_settings: Settings,
    job_settings: Settings,
    worker_session: None,
    fake_transcriber: list[Path],
) -> None:
    """文字起こしを保存しなかったときは、要約のジョブを積まないこと（TRN-19）。

    手で直された transcript を残した（TRN-17）のに要約を作り直すと、
    手の内容とかみ合わない要約が付く。
    """
    conversation_id = _create_conversation(auth_client)
    _upload(auth_client, conversation_id)
    edited = auth_client.patch(
        f"/conversations/{conversation_id}", json={"transcript": "手で直した内容"}
    )
    assert edited.status_code == 200, edited.text

    transcribe_task.transcribe_conversation(conversation_id, logged_in_user.id)

    assert _summary_jobs(get_queue(job_settings)) == []


# ================================================================ 依存の組み合わせ


def test_faster_whisper_can_decode_audio(tmp_path: Path) -> None:
    """faster-whisper が音声ファイルを読めること（TRN-16）。

    モデルは使わず、音声の読み込み（PyAV）だけを確かめる。
    ダミーの wav を 1 秒ぶん作って渡すので、モデルのダウンロードは要らない。

    なぜこのテストがあるか（実際に壊れた）:
        faster-whisper 1.2.1 は av.open(..., metadata_errors="ignore") を呼ぶが、
        PyAV 17 でこの引数が無くなった。faster-whisper 側の指定は av>=11 だけで
        上限が無いので、何もしないと最新（19 系）が入り、
        文字起こしが TypeError で必ず失敗する。

        他のテストは文字起こしの処理そのものを差し替えている（TRN-14）ため、
        この壊れ方を見つけられない。手元で本物のモデルを動かして初めて分かった。
        同じことが次に起きたとき（依存を更新したときなど）に
        CI で気づけるよう、読み込みの 1 行だけを確かめるテストを置く。

    音声を作って消す場所:
        pytest の tmp_path（テストごとの一時ディレクトリ）。
        録音をリポジトリに置かないという約束（AGENTS.md）のとおり、
        テスト用の音声もその場で作る。
    """
    # import を関数の中に書く理由は app/workers/tasks/transcribe.py と同じ
    from faster_whisper.audio import decode_audio

    wav_path = tmp_path / "dummy.wav"
    with wave.open(str(wav_path), "wb") as wav:
        wav.setnchannels(1)  # モノラル
        wav.setsampwidth(2)  # 16 bit
        wav.setframerate(16000)  # Whisper が内部で使うサンプリングレート
        wav.writeframes(b"\x00\x00" * 16000)  # 1 秒ぶんの無音

    audio = decode_audio(str(wav_path), sampling_rate=16000)

    assert len(audio) > 0, "音声を読めていない"
