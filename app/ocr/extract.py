"""読み取った行から、名刺の項目をルールで抜き出す。仕様は docs/specs/card-ocr.md §5。

ルールにしている理由（docs/12-card-ocr.md §5）:
    名刺は個人情報なので、外部の LLM には送らない。結果は下書きで、ユーザーが
    確認・修正する前提なので、完璧でなくても手入力の手間を減らせれば役に立つ。

YomiToku に依存しない純粋な関数にしている理由（OCR-18）:
    行を手で書いて渡すだけで、CI でも規則をテストできる（tests/test_ocr_extract.py）。
"""

import re
import unicodedata
from dataclasses import dataclass

import phonenumbers

from app.ocr.engine import OcrLine
from app.schemas.card_ocr import CardOcrDraft

# ---------------------------------------------------------------- 語のリスト（§5.2）

_COMPANY_MARKERS = (
    "株式会社",
    "有限会社",
    "合同会社",
    "合資会社",
    "合名会社",
    "(株)",
    "(有)",
    "一般社団法人",
    "一般財団法人",
    "公益社団法人",
    "公益財団法人",
    "特定非営利活動法人",
    "NPO法人",
    "学校法人",
    "医療法人",
    "社会福祉法人",
)
# 英語の社名は、語の区切りで判定する（"Inc" が "Incubator" に一致しないように）
_COMPANY_PATTERN = re.compile(r"\b(inc|co\.,?\s*ltd|corporation|corp|llc|k\.k)\b\.?", re.IGNORECASE)

# 役職の語は「この語で終わる」で判定する。長い語を先に並べる必要はない（endswith なので）
_TITLE_SUFFIXES = (
    "代表取締役",
    "取締役",
    "社長",
    "会長",
    "専務",
    "常務",
    "執行役員",
    "部長",
    "次長",
    "課長",
    "係長",
    "主任",
    "主査",
    "室長",
    "所長",
    "店長",
    "マネージャー",
    "マネジャー",
    "リーダー",
    "ディレクター",
    "エンジニア",
    "デザイナー",
    "コンサルタント",
    "プロデューサー",
)
_TITLE_SUFFIXES_EN = (
    "ceo",
    "cto",
    "coo",
    "cfo",
    "president",
    "manager",
    "director",
    "engineer",
    "designer",
    "consultant",
    "leader",
)
# 部署の語は「この語で終わる」で判定する。「部長」は「長」で終わるので部署にならない
_DEPARTMENT_SUFFIXES = (
    "部",
    "課",
    "室",
    "局",
    "センター",
    "グループ",
    "チーム",
    "支店",
    "営業所",
    "研究所",
)
_DEPARTMENT_SUFFIXES_EN = ("division", "department", "dept", "dept.", "group", "team")

# 住所の行を氏名と取り違えないために使う（住所は都道府県名で始まることが多い）
# fmt: off
_PREFECTURES = (
    "北海道", "青森県", "岩手県", "宮城県", "秋田県", "山形県", "福島県", "茨城県",
    "栃木県", "群馬県", "埼玉県", "千葉県", "東京都", "神奈川県", "新潟県", "富山県",
    "石川県", "福井県", "山梨県", "長野県", "岐阜県", "静岡県", "愛知県", "三重県",
    "滋賀県", "京都府", "大阪府", "兵庫県", "奈良県", "和歌山県", "鳥取県", "島根県",
    "岡山県", "広島県", "山口県", "徳島県", "香川県", "愛媛県", "高知県", "福岡県",
    "佐賀県", "長崎県", "熊本県", "大分県", "宮崎県", "鹿児島県", "沖縄県",
)
# fmt: on

# ---------------------------------------------------------------- 正規表現（§5.2）

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
# 電話番号の候補: + と数字で始まり、数字・ハイフン類・括弧・空白が続き、数字で終わる。
# OCR はハイフンを「‐」「ー」などで読むことがあるので、それらも区切りとして許す
_PHONE_CANDIDATE = re.compile(r"\+?\(?\d[\d\-‐‑–—ー()\s]{6,}\d")
_PHONE_MIN_DIGITS = 10
_PHONE_MAX_DIGITS = 13
# ラベル（候補の直前の語）。末尾の記号を除いてから比べる
_LABEL_TRAILING = ":：.． "
_FAX_LABELS = {"fax", "f", "ファックス", "ファクス"}
_TEL_LABELS = {"tel", "t", "電話", "phone", "代表"}
_MOBILE_LABELS = {"携帯", "mobile", "m", "cell", "mob"}

_NAME_EXCLUDED = re.compile(r"\d|@|〒|http|www", re.IGNORECASE)
_NAME_MIN_CHARS = 2
_NAME_MAX_CHARS = 20


@dataclass(frozen=True)
class _Line:
    """正規化した 1 行。index は上から何番目か（項目に使ったかどうかの記録に使う）。"""

    index: int
    text: str
    height: int


def extract_card_fields(lines: list[OcrLine]) -> CardOcrDraft:
    """読み取った行から、氏名・会社名・部署・役職・電話番号・メールアドレスを抜き出す。

    1 つの行は 1 つの項目にだけ使う（OCR-16）。項目を決める順番は、
    手がかりがはっきりしているもの（メール・電話・会社名・役職・部署）から先にし、
    手がかりの弱い氏名を最後に「残った行」から選ぶ。
    """
    normalized = _normalize(lines)
    used: set[int] = set()

    email = _find_email(normalized)
    phone = _find_phone(normalized)

    company_line = next((line for line in normalized if _is_company(line.text)), None)
    if company_line is not None:
        used.add(company_line.index)

    department, job_title = _find_department_and_title(normalized, used)
    name = _find_name(normalized, used)

    return CardOcrDraft(
        name=name,
        company=company_line.text if company_line is not None else None,
        department=department,
        job_title=job_title,
        phone=phone,
        email=email,
        lines=[line.text for line in normalized],
    )


def _normalize(lines: list[OcrLine]) -> list[_Line]:
    """上から順に並べ、NFKC で正規化し、空の行を捨てる（OCR-15）。

    NFKC について（docs/12-card-ocr.md §5.1）:
        全角の英数字・記号（"０３－１２３４"、"ｔａｒｏ＠"）や "㈱" を、
        標準の形（"03-1234"、"taro@"、"(株)"）にそろえる。
        以後の正規表現や語のリストは、半角の形だけを考えればよくなる。
    """
    ordered = sorted(lines, key=lambda line: (line.top, line.left))
    result: list[_Line] = []
    for line in ordered:
        text = unicodedata.normalize("NFKC", line.text).strip()
        if text:
            result.append(_Line(index=len(result), text=text, height=line.height))
    return result


def _find_email(lines: list[_Line]) -> str | None:
    for line in lines:
        match = _EMAIL.search(line.text)
        if match:
            return match.group(0)
    return None


def _find_phone(lines: list[_Line]) -> str | None:
    """電話番号を 1 つ選び、E.164（+81...）にする。

    候補ごとに、直前の語（ラベル）で順位を決める。
        0: TEL・電話（会社の代表・直通の番号として名刺の主な連絡先）
        1: 携帯・Mobile
        2: ラベルなし・その他
        除外: FAX（電話をかけても通じない）
    同じ順位なら、上の行・左の候補を選ぶ。
    """
    best: tuple[int, str] | None = None
    for line in lines:
        previous_end = 0
        for match in _PHONE_CANDIDATE.finditer(line.text):
            label = _label_before(line.text[previous_end : match.start()])
            previous_end = match.end()
            if label in _FAX_LABELS:
                continue
            number = _to_e164(match.group(0))
            if number is None:
                continue
            rank = 0 if label in _TEL_LABELS else 1 if label in _MOBILE_LABELS else 2
            if best is None or rank < best[0]:
                best = (rank, number)
    return best[1] if best is not None else None


def _label_before(text: str) -> str:
    """候補の直前の語を、小文字にし末尾の記号を除いて返す（"TEL:" → "tel"）。"""
    words = text.strip().split()
    return words[-1].rstrip(_LABEL_TRAILING).lower() if words else ""


def _to_e164(candidate: str) -> str | None:
    """日本の電話番号として正しければ E.164 にする。正しくなければ None。

    phonenumbers について（docs/12-card-ocr.md §5.2）:
        "03-1234-5678" や "+81-3-1234-5678" のような書き方の揺れを解釈し、
        局番や桁数がその国の番号として正しいかも確かめる。
        郵便番号や日付の数字を、電話番号と取り違えにくくなる。
    """
    digits = sum(character.isdigit() for character in candidate)
    if not _PHONE_MIN_DIGITS <= digits <= _PHONE_MAX_DIGITS:
        return None
    try:
        parsed = phonenumbers.parse(candidate, "JP")
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(parsed):
        return None
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def _is_company(text: str) -> bool:
    return any(marker in text for marker in _COMPANY_MARKERS) or bool(_COMPANY_PATTERN.search(text))


def _is_title_word(word: str) -> bool:
    return word.endswith(_TITLE_SUFFIXES) or word.lower().endswith(_TITLE_SUFFIXES_EN)


def _is_department_word(word: str) -> bool:
    return word.endswith(_DEPARTMENT_SUFFIXES) or word.lower().endswith(_DEPARTMENT_SUFFIXES_EN)


def _find_department_and_title(lines: list[_Line], used: set[int]) -> tuple[str | None, str | None]:
    """部署と役職を探す。使った行は used に加える。

    1 行に両方がある名刺（"営業部 部長"）も多いので、語に分けて判定する（OCR-16）。
        役職の語を含む行 … 部署の語も含めば、最初の役職の語の前で分ける（前が部署、後ろが役職）。
                           含まなければ行全体を役職とする（"Sales Manager" のように、
                           役職の語の前の語も役職の一部であることが多いため）
        役職の語を含まない行 … 部署の語を含めば、行全体を部署とする
    """
    department: str | None = None
    job_title: str | None = None
    for line in lines:
        if line.index in used:
            continue
        words = line.text.split()
        title_at = next((i for i, word in enumerate(words) if _is_title_word(word)), None)
        has_department = any(_is_department_word(word) for word in words)

        if title_at is not None and job_title is None:
            if has_department and title_at > 0 and department is None:
                department = " ".join(words[:title_at])
                job_title = " ".join(words[title_at:])
            else:
                job_title = line.text
            used.add(line.index)
        elif title_at is None and has_department and department is None:
            department = line.text
            used.add(line.index)
    return department, job_title


def _find_name(lines: list[_Line], used: set[int]) -> str | None:
    """残った行のうち、文字がいちばん大きい行を氏名とする。

    名刺では氏名をいちばん大きく印刷する慣習があるため（docs/12-card-ocr.md §5）。
    数字・メール・URL・郵便番号・住所（都道府県名で始まる行）は氏名ではないので除く。
    同じ高さなら上にある行を選ぶ（lines は上から順なので、最初に見つかったものを残す）。
    """
    best: _Line | None = None
    for line in lines:
        if line.index in used or _NAME_EXCLUDED.search(line.text):
            continue
        if line.text.startswith(_PREFECTURES):
            continue
        if not _NAME_MIN_CHARS <= len(line.text.replace(" ", "")) <= _NAME_MAX_CHARS:
            continue
        if best is None or line.height > best.height:
            best = line
    return best.text if best is not None else None
