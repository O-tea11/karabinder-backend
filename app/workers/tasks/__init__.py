"""個々の非同期タスク。

| ファイル | 処理 |
|---|---|
| ping.py | 動作確認用のサンプル（"pong: ..." を返すだけ） |
| ocr.py | 名刺画像の OCR（YomiToku）→ 項目の抽出 → 下書きの保存（app/ocr/ を使う） |
| transcribe.py | VAD で無音除去 → 文字起こし → 話者分離 |
| summarize.py | 要約・業界/課題感のタグ付け・ベクトル化 |

1 タスク 1 ファイルに分ける理由: 使うライブラリが全く異なるため
(OCR は YomiToku、文字起こしは faster-whisper、要約は LLM の API)。
import の重さも違うので、必要なタスクだけを読み込める形にしておく。
"""
