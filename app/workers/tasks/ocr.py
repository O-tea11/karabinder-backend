"""名刺画像を OCR して、下書きを保存するジョブ。仕様は docs/specs/card-ocr.md §4.2。

POST /cards/{id}/image が画像を保存した後に積み、worker が実行する。

    worker の起動（YomiToku が必要）:
        uv sync --extra ocr
        uv run python -m app.workers

このファイルの先頭で YomiToku を import しない（OCR-02）:
    API はジョブを積むために run_card_ocr を import する。ここで YomiToku を import すると、
    ocr を入れていない API の環境が起動できなくなる。YomiToku は get_ocr_engine の中で
    YomiTokuEngine を作るときにだけ読み込む。

差し替えられるようにしている関数（テストのため。tests/test_card_ocr.py）:
    open_session / get_storage_settings / get_ocr_engine
    テストは monkeypatch でこれらを差し替え、テスト用の DB のトランザクション・
    テスト用のバケット・偽物のエンジンでジョブを動かす。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache

from sqlalchemy.orm import Session

from app.core import storage
from app.core.config import Settings, get_settings
from app.crud import card as crud_card
from app.db.engine import SessionLocal
from app.models.card import Card
from app.ocr.engine import OcrEngine, YomiTokuEngine
from app.ocr.extract import extract_card_fields


@contextmanager
def open_session() -> Iterator[Session]:
    """ジョブの中で使う DB のセッション。終わったら必ず閉じる。

    worker は HTTP を通らないので、API の get_db（Depends）は使えない。
    同じ「作って、使って、閉じる」を、with で使える形にしている。
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_storage_settings() -> Settings:
    return get_settings()


@cache
def get_ocr_engine() -> OcrEngine:
    """OCR エンジンを返す。worker のプロセスの中で 1 回だけ作り、使い回す（OCR-09）。

    @cache を付ける理由:
        YomiToku はモデルの読み込みに十数秒かかる。worker は SimpleWorker で、
        ジョブを同じプロセスの中で実行するので（docs/08-job-queue.md §4）、
        一度作ったエンジンを次のジョブでもそのまま使える。
    """
    return YomiTokuEngine()


def run_card_ocr(card_id: int, job_id: str) -> None:
    """名刺画像を OCR し、抽出した項目を下書きとして保存する（OCR-07、08）。

    job_id はこのジョブ自身の ID。名刺に記録された最新のジョブ ID と比べ、
    撮り直しで新しいジョブが積まれていたら、結果を書き込まない（docs/12-card-ocr.md §7）。

    名刺の項目（name など）には書き込まない。下書きはユーザーが確認してから確定する（OCR-19）。
    """
    with open_session() as db:
        card = db.get(Card, card_id)
        if card is None or card.ocr_job_id != job_id or card.image_key is None:
            # 名刺が消えた、撮り直された（新しいジョブがある）、画像が無い。
            # どれもこのジョブの仕事はもう無いので、何もせずに終わる
            return
        image_key = card.image_key

        if not crud_card.update_card_ocr(db, card_id, job_id, status="running"):
            return

        try:
            image = storage.get_object(image_key, settings=get_storage_settings()).data
            lines = get_ocr_engine().read(image)
            draft = extract_card_fields(lines)
        except Exception:
            # 失敗を記録してから、例外を送出し直す（RQ のジョブも「失敗」にするため）。
            # rollback は、途中で DB の操作が失敗していた場合にセッションを使える状態に戻すため
            db.rollback()
            crud_card.update_card_ocr(db, card_id, job_id, status="failed")
            raise

        # 書き込む直前にもう一度ジョブ ID を確かめる（条件付きの UPDATE。OCR-07 の 4）。
        # OCR の最中に撮り直されていたら、0 行の更新になり何も書き換わらない
        crud_card.update_card_ocr(
            db, card_id, job_id, status="done", draft=draft.model_dump(mode="json")
        )
