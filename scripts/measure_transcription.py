"""文字起こしにかかる時間を測る（Issue #25 の完了条件「処理時間の目安」）。

使い方:
    uv run python -m scripts.measure_transcription <音声ファイル>

    例:
        uv run python -m scripts.measure_transcription ~/Desktop/test-10min.m4a

    -m で実行する理由:
        `python scripts/measure_transcription.py` だと、import の探索先に入るのは
        スクリプトの置き場所（scripts/）で、プロジェクトの根ではない。
        そのため `from app.core...` が ModuleNotFoundError になる。
        `-m` なら今いるディレクトリが探索先に入る。
        worker の起動（`uv run python -m app.workers`）と同じ形。

何をするか:
    1. 設定（TRANSCRIPTION_* の環境変数）どおりにモデルを読み込む
       （初回はモデルのダウンロードが走る。large-v3-turbo で 1.5 GB ほど）
    2. 音声の長さと、文字起こしにかかった時間を表示する

    モデルの読み込みと文字起こしを分けて表示する。読み込みは worker が
    起動してから最初の 1 回だけなので、2 本目以降のジョブには影響しない。

測った値の使い道:
    worker を動かす機械によって大きく変わる（CPU の世代・コア数・GPU の有無）。
    「この構成ではこのくらい」を PR とドキュメントに残し、
    ジョブの時間の上限（TRANSCRIBE_TIMEOUT_SECONDS）が妥当かを判断する材料にする。

この測定を自動テストにしない理由:
    モデルのダウンロードに数分、実行に数分かかる。CI で毎回動かすものではない。
"""

import sys
import time
from pathlib import Path

from app.core.config import get_settings
from app.core.transcription import load_model


def main() -> None:
    """音声ファイルを 1 つ受け取り、読み込みと文字起こしの時間を表示する。"""
    if len(sys.argv) < 2:
        sys.exit("使い方: uv run python -m scripts.measure_transcription <音声ファイル>")
    audio_path = Path(sys.argv[1])
    if not audio_path.exists():
        sys.exit(f"ファイルがありません: {audio_path}")

    settings = get_settings()
    print(
        f"設定: model={settings.transcription_model} "
        f"device={settings.transcription_device} "
        f"compute_type={settings.transcription_compute_type} "
        f"language={settings.transcription_language or '(自動判定)'}"
    )
    print(f"音声: {audio_path}（{audio_path.stat().st_size / 1024 / 1024:.1f} MB）")

    started = time.perf_counter()
    model = load_model(
        settings.transcription_model,
        settings.transcription_device,
        settings.transcription_compute_type,
        settings.transcription_model_dir,
    )
    load_seconds = time.perf_counter() - started
    print(f"モデルの読み込み: {load_seconds:.1f} 秒（初回はダウンロードを含む）")

    started = time.perf_counter()
    segments, info = model.transcribe(
        str(audio_path),
        language=settings.transcription_language or None,
        vad_filter=True,
    )
    # transcribe() は遅延評価なので、list に入れきるまでが実際の処理時間
    texts = [segment.text.strip() for segment in segments]
    transcribe_seconds = time.perf_counter() - started

    audio_seconds = info.duration
    print(f"音声の長さ: {audio_seconds / 60:.1f} 分（{audio_seconds:.0f} 秒）")
    print(f"文字起こし: {transcribe_seconds / 60:.1f} 分（{transcribe_seconds:.0f} 秒）")
    print(f"実時間に対する比: {transcribe_seconds / audio_seconds:.2f} 倍")
    print(f"区切りの数: {len(texts)} / 文字数: {sum(len(t) for t in texts)}")


if __name__ == "__main__":
    main()
