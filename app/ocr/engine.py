"""画像から文字の行を読み取る OCR エンジン。仕様は docs/specs/card-ocr.md §4.2〜§4.3。

OcrEngine という形（Protocol）に抽象化している理由（OCR-10、docs/12-card-ocr.md §4）:
    YomiToku は重い任意の依存（ocr）なので、CI には入れない。
    「画像を受け取り、行を返す」という形だけを決めておけば、テストでは
    決まった行を返す偽物のエンジンに差し替えて、ジョブの流れを確かめられる。

このファイルの先頭で yomitoku を import しない理由（OCR-02）:
    ocr を入れていない環境（API、CI）でも、このファイルを読み込めるようにするため。
    YomiToku・Pillow・numpy などは YomiTokuEngine の中でだけ import する。
"""

from dataclasses import dataclass
from typing import Any, Protocol

# 長い辺の上限（OCR-12）。スマホの写真（4000 x 3000 程度）をそのまま読むと遅いうえ、
# 名刺の文字を読むにはこれで十分な大きさがある
_MAX_SIDE = 2000


@dataclass(frozen=True)
class OcrLine:
    """読み取った 1 行（OCR-14）。

    座標はすべて画像の左上を原点とするピクセル。
    height は行の高さで、文字の大きさの目安になる（氏名の推定に使う。docs/12-card-ocr.md §5）。
    """

    text: str
    top: int
    left: int
    height: int


class OcrEngine(Protocol):
    """OCR エンジンの形。read を持っていれば、継承しなくてもこの型として扱える。"""

    def read(self, image: bytes) -> list[OcrLine]:
        """画像のバイト列（JPEG・PNG・HEIC・HEIF）から、読み取った行の一覧を返す。"""
        ...


class YomiTokuEngine:
    """YomiToku で文字を読み取るエンジン（`uv sync --extra ocr` が必要）。

    作るときにモデルを読み込むので、十数秒かかる（初回はダウンロードも）。
    worker の中で 1 回だけ作り、以後のジョブで使い回す（OCR-09）。
    """

    def __init__(self) -> None:
        # ここで import する理由はファイル冒頭の docstring を参照
        from yomitoku import OCR

        # GPU は無い前提で CPU を使う（OCR-13）。モデルは YomiToku の既定のもの
        self._ocr: Any = OCR(device="cpu", visualize=False)

    def read(self, image: bytes) -> list[OcrLine]:
        bgr = _decode_to_bgr(image)
        results, _ = self._ocr(bgr)
        lines: list[OcrLine] = []
        for word in results.words:
            # points は 4 隅の座標 [[x, y], ...]。回転していても扱えるよう、最小・最大で囲む
            xs = [point[0] for point in word.points]
            ys = [point[1] for point in word.points]
            lines.append(
                OcrLine(
                    text=word.content,
                    top=min(ys),
                    left=min(xs),
                    height=max(ys) - min(ys),
                )
            )
        return lines


def _decode_to_bgr(image: bytes) -> Any:
    """画像のバイト列を、YomiToku が受け取る形（OpenCV の BGR の配列）にする。

    Pillow で開く理由（OCR-11）:
        iPhone の標準の形式の HEIC は OpenCV では開けない。Pillow に pillow-heif を
        組み込むと開ける。

    exif_transpose（OCR-11）:
        スマホの写真は、画素は横倒しのまま保存し、「表示するときは 90 度回す」という
        情報を EXIF に書くことが多い。そのまま読むと文字が横倒しになるので、
        EXIF に従って回してから読む。
    """
    import io

    import numpy as np
    from PIL import Image, ImageOps
    from pillow_heif import register_heif_opener

    # Pillow が HEIC・HEIF を開けるようにする（何度呼んでも問題ない）
    register_heif_opener()

    with Image.open(io.BytesIO(image)) as opened:
        picture = ImageOps.exif_transpose(opened).convert("RGB")
    # 長い辺を上限に収める（OCR-12）。thumbnail は縦横比を保ち、小さい画像は拡大しない
    picture.thumbnail((_MAX_SIDE, _MAX_SIDE))
    rgb = np.asarray(picture)
    # Pillow は RGB、OpenCV（YomiToku）は BGR の順なので、色の並びを逆にする
    return rgb[:, :, ::-1].copy()
