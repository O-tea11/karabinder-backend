"""名刺画像の OCR（文字の読み取り）と、項目の抽出。

| ファイル | 役割 |
|---|---|
| engine.py | 画像から文字の行を読み取る（OcrEngine、YomiTokuEngine） |
| extract.py | 読み取った行から氏名・会社名などを抜き出す（ルール） |

worker（app/workers/tasks/ocr.py）から使う。FastAPI には依存しない。
仕様は docs/specs/card-ocr.md、仕組みと理由は docs/12-card-ocr.md。
"""
