"""録音を文字起こしするジョブ（Issue #25）。

仕様は docs/specs/transcription.md §4、理由は docs/14-transcription.md。

このジョブがやること:
    1. 会話記録を DB から読む
    2. 録音をストレージから取り出し、一時ファイルに書く
    3. faster-whisper で文字にする（音声は外部に送らない。TRN-01）
    4. transcript に保存する

手で試す:
    uv run python -m app.workers.tasks.transcribe <会話記録ID> <ユーザーID>
    → 表示されたジョブ ID を、そのユーザーでログインして GET /jobs/{id} で確かめる
    （worker が動いていること: uv run python -m app.workers）

route から直接呼ばない理由:
    10 分の音声で数分かかる（docs/14-transcription.md §6）。
    リクエストの中で実行すると、その間クライアントを待たせ、
    タイムアウトすれば結果も失われる（docs/08-job-queue.md §1）。
"""

import logging
import sys
import tempfile
from pathlib import Path

from redis.exceptions import RedisError

from app.core import storage
from app.core.config import get_settings
from app.crud.processing import mark_queued
from app.crud.recording import list_recordings
from app.db.engine import SessionLocal
from app.models.conversation import Conversation
from app.models.processing_step import ProcessingStepName
from app.workers.processing import mark_done, mark_failed, track
from app.workers.queue import enqueue
from app.workers.tasks.summarize import (
    SUMMARIZE_TIMEOUT_SECONDS,
    summarize_conversation,
)

logger = logging.getLogger(__name__)


def _transcribe(path: Path) -> str:
    """音声を文字にする（app/core/transcription.py を呼ぶだけ）。

    import を関数の中に書いている理由:
        app/core/transcription.py は faster-whisper を import する。
        このモジュールは API 側（録音のアップロードでジョブを積むところ）からも
        import されるので、モジュールの先頭に書くと API のプロセスまで
        機械学習のライブラリを読み込むことになる。

        実測では、API の起動時のメモリが 141 MB から 95 MB に減った
        （docs/14-transcription.md §5）。API は文字起こしを実行しないので、
        読み込む必要がない。

    関数に分けている理由:
        テストが差し替える対象をここ 1 か所にするため。
        import を関数の中に書くと、モジュールの属性として
        transcription が存在しないので、monkeypatch で差し替えられない。
    """
    from app.core import transcription

    return transcription.transcribe_audio(path)


# このジョブの時間の上限（TRN-07）。
#
# 既定のジョブの上限は 10 分（app/workers/queue.py の JOB_TIMEOUT_SECONDS）だが、
# 文字起こしは音声の長さにほぼ比例するため、それでは足りない。
#
# 録音の上限は 50 MB で、m4a・128 kbps なら約 50 分ぶん（AUD-07）。
# CPU での処理が実時間の 1 倍程度になる環境でも終わるよう、余裕を見て 2 時間にする。
# ここを短くすると、長い録音が「毎回タイムアウトで失敗する」状態になる。
TRANSCRIBE_TIMEOUT_SECONDS = 2 * 60 * 60

# 一時ファイルの拡張子。
#
# faster-whisper（PyAV）は中身を見て形式を判断するので、拡張子に意味は無い。
# それでも付けているのは、処理が落ちたときに残ったファイルを人が見て
# 「音声だ」と分かるようにするため
_SUFFIX = ".audio"


def transcribe_conversation(conversation_id: int, user_id: int, attempt: int | None = None) -> str:
    """文字起こしのジョブ。工程の状態を記録しながら本体を動かす（#70。PROC-11）。

    本体（_run_transcribe_conversation）と分けている理由:
        running にする・失敗したら failed にする、は 文字起こしそのものとは別の仕事。
        本体の中に混ぜると、どこまでが文字起こしの処理か読みづらくなる。
        with で囲めば、途中で return しても例外で抜けても記録が残る。

    attempt について（PROC-13）:
        積んだ側が渡す試行番号。行の番号と違うジョブは「古い試行」なので、
        状態を書き換えない。渡されない場合（手で積んだとき）は番号を見ない。
    """
    with track(conversation_id, ProcessingStepName.TRANSCRIPTION, attempt=attempt):
        return _run_transcribe_conversation(conversation_id, user_id, attempt)


def _run_transcribe_conversation(
    conversation_id: int, user_id: int, attempt: int | None = None
) -> str:
    """会話記録の録音を文字起こしし、transcript に保存する。

    戻り値:
        保存した文字数（人が GET /jobs/{id} で見るのは状態だけなので、
        中身は返さない）。文字起こしの本文を戻り値にすると、
        Redis に結果として残り、個人情報が増える場所が増えてしまう（JOB-11）。

    引数を ID だけにしている理由:
        RQ はジョブの引数を Redis に保存する。音声や文字起こしを渡すと
        その中身が Redis に残る。ID だけ渡し、必要なものは worker が取りに行く。

    user_id を受け取る理由:
        文字起こしのあとに要約のジョブを積む（SUM-12）ときに、
        「誰が積んだか」を引き継ぐため（JOB-03）。
        これが無いと、要約のジョブを GET /jobs/{id} で見られる人がいなくなる。

    セッションと設定を自分で用意する理由:
        worker は HTTP を通らないので、FastAPI の依存関係（get_db・get_storage_settings）
        が使えない。SessionLocal と get_settings から直接作る。
        テストはこのモジュールの SessionLocal と get_settings を差し替えて、
        テスト用の DB とバケットに向ける（TRN-14。差し替えるのは向き先だけで、
        DB もストレージも本物に接続する）。

    録音が無い・会話記録が無い場合:
        例外にせず、何もせずに終わる（ジョブは成功扱い）。
        アップロードの直後に会話記録が削除された場合などに起こりうるもので、
        やり直しても結果は変わらないため、失敗として扱う意味がない。
    """
    settings = get_settings()

    with SessionLocal() as db:
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            logger.warning("会話記録が見つかりません: id=%s", conversation_id)
            return "会話記録が見つかりません"

        # 複数の録音（#69。REC-39）なら、位置の順にキーを集める。
        # 旧方式（単一の録音）は 1 本だけのリストとして同じ道を通す
        if conversation.recording_count > 0:
            audio_keys = [recording.audio_key for recording in list_recordings(db, conversation_id)]
            if len(audio_keys) < conversation.recording_count:
                # そろう前に積まれた（#70 で扱う再試行など）。つないだ原文が
                # 途中までになるので、ここでは何もしない
                logger.warning(
                    "録音がそろっていません: id=%s（%d/%d 本）",
                    conversation_id,
                    len(audio_keys),
                    conversation.recording_count,
                )
                return "録音がそろっていません"
        elif conversation.audio_key is not None:
            audio_keys = [conversation.audio_key]
        else:
            logger.warning("録音がありません: id=%s", conversation_id)
            return "録音がありません"

    # ストレージから取り出し、一時ファイルに書く。
    #
    # ファイルにする理由:
    #   faster-whisper はファイルのパスか、file-like なオブジェクトを受け取る。
    #   バイト列をそのまま渡せないため、一時ファイルを介す。
    # 消し方:
    #   録音は第三者の声を含むので、処理が終わったら残さない（TRN-08）。
    #   一時ディレクトリを作り、with を抜けるときに中身ごと消す。
    #   NamedTemporaryFile(delete=True) を使わないのは、Windows では
    #   「開いたままだと他のプロセスから読めない」ためで、
    #   faster-whisper にパスを渡して読ませる今回の形と相性が悪い。
    # settings を明示して渡す理由:
    #   route は get_storage_settings（依存関係）で受け取った設定を渡すが、
    #   worker には依存関係が無い。ここで get_settings() を呼んで渡すことで、
    #   テストがこのモジュールの get_settings を差し替えれば
    #   テスト用のバケットに向けられる（route の dependency_overrides と同じ役割）
    # 録音ごとに文字起こしして、位置の順につなぐ（REC-39）。
    #
    # 1 本にまとめてから渡さない理由:
    #   m4a や mp3 はバイト列をつないでも 1 つの音声にならない（形式の箱が壊れる）。
    #   変換の道具（ffmpeg）を増やすより、1 本ずつ文字起こししてから
    #   文字をつなぐ方が、持ち込むものが少ない。
    #
    # 区切りに改行を入れる理由:
    #   録音の切れ目は話の切れ目でもある。つなぎ目が文の途中に見えないようにする。
    parts: list[str] = []
    with tempfile.TemporaryDirectory() as work_dir:
        for position, audio_key in enumerate(audio_keys, start=1):
            stored = storage.get_object(audio_key, settings=settings)
            audio_path = Path(work_dir) / f"conversation-{conversation_id}-{position}{_SUFFIX}"
            audio_path.write_bytes(stored.data)
            parts.append(_transcribe(audio_path))
            # 文字起こしが済んだ音声は、次を読む前に消す（第三者の声を残さない。TRN-08）
            audio_path.unlink()
    text = "\n".join(part for part in parts if part)

    with SessionLocal() as db:
        # 読み直す理由:
        #   文字起こしの間（数分）に会話記録が削除・編集されている可能性がある。
        #   最初に読んだオブジェクトを使い回すと、古い内容で上書きしてしまう
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            logger.warning("文字起こし中に会話記録が削除されました: id=%s", conversation_id)
            return "会話記録が削除されました"
        # 空のときだけ保存する理由（TRN-17）:
        #   文字起こしには数分かかる。その間に利用者が PATCH で transcript を
        #   手で入力・修正していることがあり、無条件に代入するとそれを消してしまう。
        #   録音を録り直したときは、アップロードの側で transcript を
        #   空に戻している（TRN-18）ので、新しい文字起こしはここで保存される。
        #   録り直しで 2 つのジョブが並んだ場合も、先に書いた方が残る
        #   （どちらも「空のときだけ書く」ので、古い録音の結果が
        #   新しい結果を潰すことはない）。
        if conversation.transcript is not None:
            logger.warning(
                "文字起こし中に transcript が埋まっていたため保存しません: id=%s", conversation_id
            )
            return "すでに文字起こしがあるため保存しませんでした"
        conversation.transcript = text
        db.commit()
    # 保存できたところで done にする（PROC-11）。
    # 動き終わっただけでは done にしない（結果が入っていないことがあるため）
    mark_done(conversation_id, ProcessingStepName.TRANSCRIPTION, attempt=attempt)

    logger.info("文字起こしを保存しました: id=%s / %d 文字", conversation_id, len(text))

    # 要約のジョブを積む（SUM-12）。
    #
    # ここで積む理由:
    #   要約の材料は文字起こしなので、保存できたときにだけ積む。
    #   アップロードの時点で積むと、文字起こしが終わる前に動いてしまう。
    #
    # settings を渡す理由:
    #   worker には FastAPI の依存関係が無い（JOB-12 の差し替えが使えない）。
    #   設定を渡しておくと、テストがこのモジュールの get_settings を差し替えるだけで、
    #   テスト用の Redis（DB 15）に積ませられる。
    # 要約の受け付けも記録する（PROC-10）。
    # 積む直前に書くので、ジョブが動き出したときには行がある
    with SessionLocal() as db:
        summary_attempt = mark_queued(db, conversation_id, ProcessingStepName.SUMMARY)
    try:
        enqueue(
            summarize_conversation,
            conversation_id,
            user_id,
            summary_attempt,
            user_id=user_id,
            timeout=SUMMARIZE_TIMEOUT_SECONDS,
            settings=settings,
        )
    except RedisError:
        # 文字起こしの保存は終わっているので、ジョブ全体は成功として扱う。
        # 要約は `uv run python -m app.workers.tasks.summarize <ID> <ユーザーID>` で積み直せる
        #
        # 積めなかった工程を queued のままにしない（#70。セルフレビューで気づいた）:
        #   「誰も積んでいないのに待機中」になり、画面が待ち続ける（PROC-23）
        mark_failed(conversation_id, ProcessingStepName.SUMMARY, attempt=summary_attempt)
        logger.exception("要約のジョブを積めませんでした: id=%s", conversation_id)
        return f"{len(text)} 文字（要約のジョブは積めませんでした）"

    return f"{len(text)} 文字"


if __name__ == "__main__":
    # import をここに書く理由は app/workers/tasks/ping.py と同じ
    from app.workers.tasks.transcribe import (
        transcribe_conversation as importable_transcribe,
    )

    if len(sys.argv) < 3:
        sys.exit("使い方: uv run python -m app.workers.tasks.transcribe <会話記録ID> <ユーザーID>")
    target_id = int(sys.argv[1])
    owner_id = int(sys.argv[2])
    job = enqueue(
        importable_transcribe,
        target_id,
        owner_id,
        user_id=owner_id,
        timeout=TRANSCRIBE_TIMEOUT_SECONDS,
    )
    print(f"ジョブを積みました: {job.id}（会話記録 {target_id}）")
