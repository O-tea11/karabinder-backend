"""読み取った行から名刺の項目を抽出する処理のテスト。

仕様書 docs/specs/card-ocr.md §5 と §7 の T-01〜T-05・T-15・T-16 に対応する。
YomiToku を使わない（OCR の結果の行を手で書いて渡す）ので、CI でも動く。
名刺の内容はすべて架空のもの。
"""

import random

import pytest

from app.ocr.engine import OcrLine
from app.ocr.extract import extract_card_fields


def line(text: str, top: int, height: int = 20, left: int = 60) -> OcrLine:
    return OcrLine(text=text, top=top, left=left, height=height)


# YomiToku でダミーの名刺画像を読んだときに近い行（docs/15-card-ocr.md §2）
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
        # ---- 空白の無い行（OCR は空白を落としがち。OCR-25 の 1）
        ("営業部部長", "営業部", "部長"),
        ("営業本部本部長", "営業本部", "本部長"),
        ("経営企画室室長", "経営企画室", "室長"),
        ("開発部マネージャー", "開発部", "マネージャー"),
        ("東日本営業部営業課課長", "東日本営業部営業課", "課長"),
        ("情報システム部部長代理", "情報システム部", "部長代理"),
        ("営業本部 第一営業部部長", "営業本部 第一営業部", "部長"),
        # 前が部署の語尾そのもの（グループ・チーム）だけなら分けない。
        # 「グループリーダー」は 1 つの役職
        ("グループリーダー", None, "グループリーダー"),
        ("チームリーダー", None, "チームリーダー"),
        ("技術部グループリーダー", "技術部", "グループリーダー"),
        # 後ろが「長」で始まる位置では分けない。「営業部長」は 1 つの役職
        ("営業部長", None, "営業部長"),
        ("営業部長代理", None, "営業部長代理"),
        # ---- 記号の区切り（OCR-22）。切り出すので、区切りの記号は残らない
        ("営業部/部長", "営業部", "部長"),
        ("営業部 / 部長", "営業部", "部長"),
        ("営業部・部長", "営業部", "部長"),
        ("営業部 | 部長", "営業部", "部長"),
        # 語の中の「・」は、切り出した元の文字列にそのまま残る
        (
            "マーケティング・コミュニケーション部 部長",
            "マーケティング・コミュニケーション部",
            "部長",
        ),
        ("プロダクト・マネージャー", None, "プロダクト・マネージャー"),
        # ---- 増やした部署の語（OCR-24）
        ("東京支社 支社長", "東京支社", "支社長"),
        ("情報システム部門 マネージャー", "情報システム部門", "マネージャー"),
        ("技術本部 開発センター センター長", "技術本部 開発センター", "センター長"),
        ("Sales Division Manager", "Sales Division", "Manager"),
        # ---- 前の語が部署でなければ行全体を役職にする（OCR-25 の 3）
        ("取締役 営業本部長", None, "取締役 営業本部長"),
        ("Senior Software Engineer", None, "Senior Software Engineer"),
        # 語の末尾のカンマは判定のときだけ取り除く（OCR-22）
        ("Manager, Sales", None, "Manager, Sales"),
        # ---- 最後の語が部署の語でない行は部署にしない（OCR-26）
        ("サンプルビジネスセンター 5F", None, None),
        # 「を」「が」を含む行は文章（キャッチコピー）なので部署にしない（OCR-26）
        ("未来をつくるチーム", None, None),
        ("笑顔が集まるチーム", None, None),
        # ---- 店・統括（OCR-24）
        ("渋谷店 店長", "渋谷店", "店長"),
        ("渋谷店店長", "渋谷店", "店長"),
        ("マーケティング統括 ディレクター", "マーケティング統括", "ディレクター"),
        # ---- 役職が先・部署が後（OCR-25 の 0）
        ("部長 営業部", "営業部", "部長"),
        ("Manager, Sales Department", "Sales Department", "Manager"),
        ("Manager Sales Department", "Sales Department", "Manager"),
        ("Senior Manager Sales Department", "Sales Department", "Senior Manager"),
    ],
)
def test_department_and_job_title(text: str, department: str | None, job_title: str | None) -> None:
    draft = extract_card_fields([line(text, 100)])

    assert draft.department == department
    assert draft.job_title == job_title


@pytest.mark.parametrize(
    "title",
    [
        # 日本語（OCR-23）。「〜長」「〜士」は一つずつ書いた語だけ
        "部長代理",
        "課長補佐",
        "主幹",
        "参事",
        "主事",
        "顧問",
        "監査役",
        "相談役",
        "理事",
        "理事長",
        "代表理事",
        "工場長",
        "センター長",
        "グループ長",
        "支社長",
        "院長",
        "教授",
        "准教授",
        "弁護士",
        "税理士",
        "公認会計士",
        "社会保険労務士",
        "一級建築士",
        "医師",
        "薬剤師",
        "営業担当",
        "アシスタント",
        "スペシャリスト",
        "アナリスト",
        "プログラマー",
        "アーキテクト",
        "オーナー",
        "代表",
        "フェロー",
        "チーフ",
        "スタッフ",
        "営業",
        "法人営業",
        # 英語（大文字小文字を問わない）
        "Chief Technology Officer",
        "Executive Officer",
        "Head of Sales",
        "Founder",
        "Co-Founder",
        "VP of Engineering",
        "Partner",
        "Associate",
        "Account Executive",
    ],
)
def test_added_job_titles(title: str) -> None:
    """リストに加えた役職の語が、役職として取れること（T-03、OCR-23）。"""
    draft = extract_card_fields([line(title, 100), line("見本 太郎", 200, 50)])

    assert draft.job_title == title
    assert draft.name == "見本 太郎"


@pytest.mark.parametrize("name", ["博士", "信長"])
def test_one_character_suffix_does_not_make_title(name: str) -> None:
    """「〜士」「〜長」で終わる氏名を役職にしないこと（OCR-23）。

    語尾 1 文字で判定すると、博士（ひろし）や信長のような名前が役職になる。
    """
    draft = extract_card_fields([line(f"見本 {name}", 200, 50)])

    assert draft.job_title is None
    assert draft.name == f"見本 {name}"


@pytest.mark.parametrize(
    "text",
    ["代表 03-1234-5678", "Director: director@example.com", "〒100-0001 東京都千代田区 営業部"],
)
def test_contact_lines_are_not_title_or_department(text: str) -> None:
    """連絡先の行を、役職・部署にしないこと（T-03、OCR-21）。

    「代表」は役職の語でもあり、電話番号のラベルでもある。
    """
    draft = extract_card_fields([line(text, 100)])

    assert draft.job_title is None
    assert draft.department is None


@pytest.mark.parametrize(
    ("company_line", "company", "department", "job_title"),
    [
        ("株式会社サンプル 営業部", "株式会社サンプル", "営業部", "課長"),
        ("サンプル株式会社 営業部", "サンプル株式会社", "営業部", "課長"),
        ("株式会社 サンプル 営業部", "株式会社 サンプル", "営業部", "課長"),
        ("株式会社サンプル 代表取締役", "株式会社サンプル", None, "代表取締役"),
        ("株式会社サンプル 営業部 部長", "株式会社サンプル", "営業部", "部長"),
        # 目印（株式会社）だけの語の直後は社名の一部。研究所で終わっていても分けない
        ("株式会社 サンプル技術研究所", "株式会社 サンプル技術研究所", None, "課長"),
        # 英語の社名の行は分けない
        ("Sample Co., Ltd. Sales Department", "Sample Co., Ltd. Sales Department", None, "課長"),
    ],
)
def test_company_line_with_department(
    company_line: str, company: str, department: str | None, job_title: str
) -> None:
    """T-16: 会社名の後ろの部署・役職を分けること（OCR-28）。

    分けないと、会社名の行の部署が会社名に入り、部署が空になる。
    役職の行が別にあるときは、会社名の行の役職より先に見つかったものを使う（OCR-27）。
    """
    lines = [line(company_line, 60)]
    if job_title == "課長":
        lines.append(line("課長", 100))

    draft = extract_card_fields(lines)

    assert (draft.company, draft.department, draft.job_title) == (company, department, job_title)


@pytest.mark.parametrize(
    ("texts", "department", "job_title"),
    [
        # 部署が 2 行（OCR-27）
        (["営業本部", "第一営業部", "課長"], "営業本部 第一営業部", "課長"),
        (
            ["マーケティング本部", "ブランド戦略グループ", "グループ長"],
            "マーケティング本部 ブランド戦略グループ",
            "グループ長",
        ),
        # 部署だけの行の直後の「部署 役職」の行は、部署の部分をつなぐ
        (["営業本部", "第一営業部 課長"], "営業本部 第一営業部", "課長"),
        # 役職が 2 行
        (["執行役員", "営業本部長"], None, "執行役員 営業本部長"),
        (["営業部", "執行役員", "部長"], "営業部", "執行役員 部長"),
        # 役職が先の行
        (["部長", "営業部"], "営業部", "部長"),
        # 日英併記はつながない
        (["営業部 部長", "Sales Department Manager"], "営業部", "部長"),
        (["部長", "Sales Manager"], None, "部長"),
        (["営業部", "Sales Department", "部長"], "営業部", "部長"),
    ],
)
def test_multiline_department_and_title(
    texts: list[str], department: str | None, job_title: str | None
) -> None:
    """T-16: すぐ下の行が続きなら、部署・役職をつなぐこと（OCR-27）。"""
    lines = [line(text, 100 + i * 40) for i, text in enumerate(texts)]
    lines.append(line("見本 太郎", 400, 50))

    draft = extract_card_fields(lines)

    assert (draft.department, draft.job_title) == (department, job_title)
    assert draft.name == "見本 太郎"


def test_multiline_does_not_join_taller_line() -> None:
    """T-16: 前の行より文字が大きい行（氏名）は、役職の続きにしないこと（OCR-27）。

    役職の行のすぐ下に氏名がある名刺で、氏名が役職の語で終わっていても（念のため）
    役職につながず、氏名として残す。
    """
    lines = [line("部長", 100), line("見本 店長", 140, 50)]

    draft = extract_card_fields(lines)

    assert draft.job_title == "部長"
    assert draft.name == "見本 店長"


def test_company_line_remainder_is_not_joined() -> None:
    """T-16: 会社名の行から分けた役職に、下の行をつながないこと（OCR-27, OCR-28）。"""
    lines = [line("株式会社サンプル 代表取締役", 60), line("代表取締役", 100)]

    draft = extract_card_fields(lines)

    assert draft.job_title == "代表取締役"


def test_multiline_requires_adjacent_lines() -> None:
    """T-16: 間に他の行がある部署の行はつながないこと（OCR-27）。"""
    lines = [
        line("営業部", 100),
        line("見本 太郎", 140, 50),
        line("開発部", 200),
        line("部長", 240),
    ]

    draft = extract_card_fields(lines)

    assert draft.department == "営業部"
    assert draft.job_title == "部長"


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


@pytest.mark.parametrize("name", ["阿部 太郎", "服部 一郎", "岡部 花子", "長谷部 誠", "日下部 健"])
@pytest.mark.parametrize(
    "layout",
    ["氏名が部署より上", "部署の行が無い", "役職も部署も無い"],
)
def test_name_ending_with_department_suffix(name: str, layout: str) -> None:
    """T-15: 姓が「部」で終わる氏名を部署にせず、氏名として選ぶこと（OCR-26）。

    以前は「部で終わる語を含む行」を部署にしていたので、阿部 太郎 が部署になり、
    氏名が空になったり、部署の行（営業部）が氏名になったりした。
    """
    rows = {
        "氏名が部署より上": [
            line("株式会社サンプル", 20, 24),
            line(name, 60, 48),
            line("営業部", 120),
            line("部長", 160),
        ],
        "部署の行が無い": [line("株式会社サンプル", 20, 24), line("部長", 60), line(name, 120, 48)],
        "役職も部署も無い": [line("株式会社サンプル", 20, 24), line(name, 60, 48)],
    }[layout]

    draft = extract_card_fields(rows)

    assert draft.name == name
    assert draft.department == ("営業部" if layout == "氏名が部署より上" else None)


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
