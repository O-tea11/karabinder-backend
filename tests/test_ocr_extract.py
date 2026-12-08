"""読み取った行から名刺の項目を抽出する処理のテスト。

仕様書 docs/specs/card-ocr.md §5 と §7 の T-01〜T-05 に対応する。
YomiToku を使わない（OCR の結果の行を手で書いて渡す）ので、CI でも動く。
名刺の内容はすべて架空のもの。
"""

import random

import pytest

from app.ocr.engine import OcrLine
from app.ocr.extract import extract_card_fields


def line(text: str, top: int, height: int = 20, left: int = 60) -> OcrLine:
    return OcrLine(text=text, top=top, left=left, height=height)


# YomiToku でダミーの名刺画像を読んだときに近い行（docs/12-card-ocr.md §2）
TYPICAL_CARD = [
    line("株式会社サンプル商事", 60, 28),
    line("営業本部 第一営業部", 117, 22),
    line("課長", 156, 24),
    line("見本 太郎", 239, 51),
    line("みほん たろう", 306, 20),
    line("TEL 03-1234-5678 携帯 090-1234-5678", 386, 21),
    line("Email: taro.mihon@example.com", 427, 22),
    line("〒100-0001 東京都千代田区千代田1-1", 466, 19),
]


# ================================================================ T-01 典型的な名刺


def test_extracts_all_fields_from_typical_card() -> None:
    # OCR は行を上から順に返すとは限らない（YomiToku は下から返すこともある）ので、並びを崩して渡す
    shuffled = TYPICAL_CARD.copy()
    random.Random(0).shuffle(shuffled)

    draft = extract_card_fields(shuffled)

    assert draft.name == "見本 太郎"
    assert draft.company == "株式会社サンプル商事"
    assert draft.department == "営業本部 第一営業部"
    assert draft.job_title == "課長"
    assert draft.phone == "+81312345678"
    assert draft.email == "taro.mihon@example.com"
    # 読み取った行は、上から順に並ぶ
    assert draft.lines == [item.text for item in TYPICAL_CARD]


# ================================================================ T-02 電話番号


@pytest.mark.parametrize(
    ("texts", "expected"),
    [
        # FAX の番号は選ばない
        (["TEL 03-1234-5678 FAX 03-1234-5679"], "+81312345678"),
        (["FAX 03-1234-5679", "TEL 03-1234-5678"], "+81312345678"),
        (["F 03-1234-5679", "T 03-1234-5678"], "+81312345678"),
        # TEL を携帯より優先する（携帯が先に書かれていても）
        (["Mobile 090-1234-5678", "TEL 03-1234-5678"], "+81312345678"),
        # TEL が無ければ携帯
        (["FAX 03-1234-5679", "携帯 090-1234-5678"], "+819012345678"),
        # ラベルが無い番号でもよい
        (["03-1234-5678"], "+81312345678"),
        # 書き方の揺れ
        (["(03) 1234-5678"], "+81312345678"),
        (["Tel: +81-3-1234-5678"], "+81312345678"),
        (["ＴＥＬ ０３－１２３４－５６７８"], "+81312345678"),
        # 電話番号ではない数字
        (["〒100-0001 東京都千代田区千代田1-1"], None),
        (["2026-12-08"], None),
        (["TEL 00-0000-0000"], None),
        (["FAX 03-1234-5679"], None),
    ],
)
def test_phone(texts: list[str], expected: str | None) -> None:
    lines = [line(text, top=100 + i * 40) for i, text in enumerate(texts)]

    assert extract_card_fields(lines).phone == expected


# ================================================================ T-03 部署と役職


@pytest.mark.parametrize(
    ("text", "department", "job_title"),
    [
        ("営業部 部長", "営業部", "部長"),
        ("開発本部 シニアエンジニア", "開発本部", "シニアエンジニア"),
        ("東日本営業部 営業課 課長", "東日本営業部 営業課", "課長"),
        # 「部長」は「部」ではなく「長」で終わるので、部署にはならない
        ("部長", None, "部長"),
        ("代表取締役社長", None, "代表取締役社長"),
        ("Sales Manager", None, "Sales Manager"),
        ("技術開発センター", "技術開発センター", None),
        ("Engineering Department", "Engineering Department", None),
    ],
)
def test_department_and_job_title(text: str, department: str | None, job_title: str | None) -> None:
    draft = extract_card_fields([line(text, 100)])

    assert draft.department == department
    assert draft.job_title == job_title


def test_department_ignores_company_line() -> None:
    """会社名の行は、部署の語（〜部など）を含んでいても部署にしない。"""
    draft = extract_card_fields([line("株式会社サンプル 営業部", 60), line("課長", 100)])

    assert draft.company == "株式会社サンプル 営業部"
    assert draft.department is None


@pytest.mark.parametrize(
    "text",
    [
        "株式会社サンプル",
        "サンプル株式会社",
        "(株)サンプル",
        "㈱サンプル",
        "Sample Co., Ltd.",
        "Sample Inc.",
    ],
)
def test_company(text: str) -> None:
    assert extract_card_fields([line(text, 60)]).company is not None


# ================================================================ T-04 氏名


def test_name_is_the_largest_remaining_line() -> None:
    lines = [
        # 会社名・住所・URL・数字の行は、文字が大きくても氏名にしない
        line("株式会社サンプル", 20, 60),
        line("大阪府大阪市北区梅田1-1", 300, 80),
        line("www.example.com", 340, 70),
        line("2026", 380, 90),
        line("山田 花子", 150, 40),
        line("やまだ はなこ", 200, 18),
    ]

    assert extract_card_fields(lines).name == "山田 花子"


def test_name_tie_prefers_upper_line() -> None:
    lines = [line("下の行", 200, 40), line("上の行", 100, 40)]

    assert extract_card_fields(lines).name == "上の行"


# ================================================================ T-05 何も見つからない


def test_no_fields_found() -> None:
    lines = [line("", 10), line("   ", 20), line("2026-12-08", 30), line("https://example.com", 40)]

    draft = extract_card_fields(lines)

    assert draft.model_dump(exclude={"lines"}) == {
        "name": None,
        "company": None,
        "department": None,
        "job_title": None,
        "phone": None,
        "email": None,
    }
    # 空の行は捨て、残りは上から順に並ぶ
    assert draft.lines == ["2026-12-08", "https://example.com"]


def test_email_full_width_is_normalized() -> None:
    draft = extract_card_fields([line("ｔａｒｏ＠ｅｘａｍｐｌｅ．ｃｏｍ", 100)])

    assert draft.email == "taro@example.com"
