"""音声を文字にする（faster-whisper）。

仕様は docs/specs/transcription.md、理由は docs/14-transcription.md。

音声を外部に送らない:
    会話には第三者（相手）の声が入る。クラウドの文字起こし API に送ると、
    個人情報の第三者提供（外国にある第三者への提供を含む）の検討が必要になる。
    worker の中で処理すれば、音声は自分たちのサーバーから出ない（TRN-01）。

FastAPI にもストレージにも DB にも依存させない:
    「このファイルを文字にする」だけを行う。呼ぶのは worker
    （app/workers/tasks/transcribe.py）で、音声の取得と保存はそちらの仕事。
    分けておくと、この関数は手元のファイルでも試せる。
"""

import logging
from functools import cache
from pathlib import Path

from faster_whisper import WhisperModel

from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)


@cache
def load_model(model: str, device: str, compute_type: str, download_root: str) -> WhisperModel:
    """モデルを読み込む。同じ設定なら 1 回だけ読み込んで使い回す。

    公開している（名前を _ で始めていない）理由:
        読み込みと文字起こしの時間を別々に測りたいので、
        scripts/measure_transcription.py からも呼ぶ。

    @cache を付ける理由:
        モデルの読み込みには数秒〜数十秒かかり、メモリも数 GB 使う。
        ジョブごとに読み込むと、文字起こしの時間の大半が読み込みになる。
        worker は 1 つのプロセスで次々にジョブを処理するので、
        1 回読み込めば以降のジョブで使える。

    引数を文字列だけにしている理由:
        @cache は引数をキーにして結果を覚える。Settings のような
        オブジェクトを渡すと「同じ設定の別オブジェクト」が別のキーになり、
        読み込みが繰り返される。

    初回はモデル（large-v3-turbo で 1.5 GB ほど）のダウンロードが走る。
    download_root に置かれ、2 回目からはそこから読む（TRN-04）。
    """
    logger.info("文字起こしのモデルを読み込みます: %s (%s, %s)", model, device, compute_type)
    return WhisperModel(
        model,
        device=device,
        compute_type=compute_type,
        download_root=download_root,
    )


def transcribe_audio(path: Path, *, settings: Settings | None = None) -> str:
    """音声ファイルを文字にして返す。

    返すもの:
        区切りごとの文字列をつないだ 1 つの文字列（TRN-05）。
        話者の分離（誰が話したか）は別 Issue で扱う。

    vad_filter=True について:
        VAD（Voice Activity Detection）は「人が話している区間」を見つける仕組み。
        無音を飛ばすので速くなり、無音に対して文字をでっち上げる
        （ハルシネーション）ことも減る（docs/14-transcription.md §4）。

    segments が遅延評価である点に注意:
        faster-whisper の transcribe() は、すぐには処理せず
        「区切りを順に返す反復子」を返す。for で回した時点で処理が走る。
        そのため、ここで list に入れきるまでが実際の処理時間になる。

    language を指定する理由:
        自動判定は短い音声や雑音で外すことがある。社内の会話は日本語なので
        既定で ja を指定する（空文字のときは自動判定にする）。
    """
    settings = settings or get_settings()
    model = load_model(
        settings.transcription_model,
        settings.transcription_device,
        settings.transcription_compute_type,
        settings.transcription_model_dir,
    )

    segments, info = model.transcribe(
        str(path),
        language=settings.transcription_language or None,
        vad_filter=True,
    )
    texts = [segment.text.strip() for segment in segments]
    logger.info(
        "文字起こしが終わりました: 音声 %.1f 秒 / 区切り %d 個",
        info.duration,
        len(texts),
    )
    # 区切りの間は空白でつなぐ。日本語では不要に見えるが、
    # 英語が混ざる会話（社名や製品名）で単語がくっつくのを防ぐ
    return " ".join(text for text in texts if text)
