"""本物の YomiToku で、ダミーの名刺画像を読むテスト（仕様書 docs/specs/card-ocr.md T-14）。

`uv sync --extra ocr` で YomiToku を入れた環境でだけ動く。入っていなければ skip する
（CI では入れないので skip される。docs/12-card-ocr.md §4）。

初回はモデルを HuggingFace からダウンロードするので時間がかかる（以後はキャッシュを使う）。
画像や文字を外部に送ることはない。

テストの名刺画像:
    実在の名刺画像はリポジトリに入れない（個人情報のため）。架空の内容を、
    YomiToku に同梱されているフォント（M PLUS 1p）でテストの中で描いて作る。
"""

import io
from pathlib import Path

import pytest

yomitoku = pytest.importorskip("yomitoku")

# YomiToku の内部（torchvision）が出す非推奨の警告。このプロジェクトのコードではないので表示しない
pytestmark = pytest.mark.filterwarnings("ignore::UserWarning:torchvision")

from PIL import Image, ImageDraw, ImageFont  # noqa: E402  ocr を入れた環境でだけ読み込む
from pillow_heif import register_heif_opener  # noqa: E402

from app.ocr.engine import YomiTokuEngine  # noqa: E402
from app.ocr.extract import extract_card_fields  # noqa: E402

_FONT = Path(yomitoku.__file__).parent / "resource" / "MPLUS1p-Medium.ttf"

# EXIF の Orientation タグの番号と、「表示するときに時計回りに 90 度回す」を表す値
_EXIF_ORIENTATION = 0x0112
_ROTATE_90_CW_TO_DISPLAY = 6


def _dummy_card() -> Image.Image:
    """架空の名刺（91 x 55 mm の比率）を描く。"""
    image = Image.new("RGB", (910, 550), "white")
    draw = ImageDraw.Draw(image)

    def text(xy: tuple[int, int], value: str, size: int) -> None:
        draw.text(xy, value, fill="black", font=ImageFont.truetype(str(_FONT), size))

    text((60, 50), "株式会社サンプル商事", 34)
    text((60, 110), "営業本部 第一営業部", 26)
    text((60, 150), "課長", 26)
    text((60, 220), "見本 太郎", 64)
    text((60, 300), "みほん たろう", 24)
    text((60, 380), "TEL 03-1234-5678  FAX 03-1234-5679", 24)
    text((60, 420), "Email: taro.mihon@example.com", 24)
    text((60, 460), "〒100-0001 東京都千代田区千代田1-1", 22)
    return image


def _png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _jpeg_rotated_with_exif(image: Image.Image) -> bytes:
    """スマホの写真と同じく「画素は横倒し、EXIF に向きの情報」の JPEG を作る。

    rotate(90) は反時計回りに 90 度回す。EXIF に「表示するときは時計回りに 90 度回す」と
    書いておくと、EXIF に従って回した結果が元の向きになる（OCR-11）。
    """
    rotated = image.rotate(90, expand=True)
    exif = Image.Exif()
    exif[_EXIF_ORIENTATION] = _ROTATE_90_CW_TO_DISPLAY
    buffer = io.BytesIO()
    rotated.save(buffer, format="JPEG", quality=95, exif=exif)
    return buffer.getvalue()


def _heic(image: Image.Image) -> bytes:
    """iPhone の標準の形式（HEIC）にする。pillow-heif を組み込むと Pillow で保存できる。"""
    register_heif_opener()
    buffer = io.BytesIO()
    image.save(buffer, format="HEIF", quality=90)
    return buffer.getvalue()


@pytest.fixture(scope="module")
def engine() -> YomiTokuEngine:
    # モデルの読み込みに十数秒かかるので、このファイルのテストで 1 つを使い回す
    return YomiTokuEngine()


@pytest.mark.parametrize(
    "encode", [_png, _jpeg_rotated_with_exif, _heic], ids=["png", "jpeg-exif", "heic"]
)
def test_yomitoku_reads_dummy_card(engine: YomiTokuEngine, encode: object) -> None:
    assert callable(encode)
    image_bytes: bytes = encode(_dummy_card())

    draft = extract_card_fields(engine.read(image_bytes))

    # OCR は氏名の間の空白を詰めて読むことがある
    assert draft.name is not None
    assert draft.name.replace(" ", "") == "見本太郎"
    assert draft.company == "株式会社サンプル商事"
    assert draft.department == "営業本部 第一営業部"
    assert draft.job_title == "課長"
    assert draft.phone == "+81312345678"
    assert draft.email == "taro.mihon@example.com"
