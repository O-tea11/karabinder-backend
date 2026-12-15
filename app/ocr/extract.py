"""読み取った行から、名刺の項目をルールで抜き出す。仕様は docs/specs/card-ocr.md §5。

ルールにしている理由（docs/15-card-ocr.md §5）:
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

# 役職の語は「この語で終わる」で判定する（docs/specs/card-ocr.md OCR-23）。
# 長い語を先に並べる必要はない（endswith なので）。
#
# 「〜長」「〜士」「〜師」のような 1 文字の語尾を入れない理由:
#   博士（ひろし）・信長 のような氏名に一致して、氏名が役職になってしまう。
#   役職の語は一つずつ書く。足りない語は、見つかったときに足す
_TITLE_SUFFIXES = (
    # 役員
    "代表取締役",
    "取締役",
    "社長",
    "会長",
    "専務",
    "常務",
    "執行役員",
    "監査役",
    "相談役",
    "顧問",
    "代表",
    "代表社員",
    "理事",
    "理事長",
    "オーナー",
    "フェロー",
    # 〜長（「長」だけで判定しない。上の理由）
    "部長",
    "本部長",
    "次長",
    "課長",
    "係長",
    "室長",
    "所長",
    "店長",
    "支社長",
    "工場長",
    "センター長",
    "グループ長",
    "チーム長",
    "部門長",
    "局長",
    "院長",
    "学長",
    "校長",
    "園長",
    "館長",
    "事務長",
    "編集長",
    # 役職に添える語（部長代理・課長補佐など）
    "代理",
    "補佐",
    # 一般の役職
    "主任",
    "主査",
    "主幹",
    "参事",
    "主事",
    "担当",
    "チーフ",
    "スタッフ",
    "アシスタント",
    # 職種としての「営業」「法人営業」。「営業部」は「部」で終わるので部署のまま
    "営業",
    "秘書",
    # 職種
    "マネージャー",
    "マネジャー",
    "リーダー",
    "ディレクター",
    "エンジニア",
    "デザイナー",
    "コンサルタント",
    "プロデューサー",
    "プランナー",
    "スペシャリスト",
    "アナリスト",
    "プログラマー",
    "アーキテクト",
    "研究員",
    # 大学・士業・医療（「〜士」「〜師」だけで判定しない。上の理由）
    "教授",
    "講師",
    "助教",
    "弁護士",
    "弁理士",
    "税理士",
    "会計士",
    "司法書士",
    "行政書士",
    "労務士",
    "建築士",
    "医師",
    "看護師",
    "薬剤師",
)
_TITLE_SUFFIXES_EN = (
    "ceo",
    "cto",
    "coo",
    "cfo",
    "president",
    "chairman",
    "officer",
    "executive",
    "founder",
    "partner",
    "associate",
    "head",
    "vp",
    "manager",
    "director",
    "engineer",
    "designer",
    "consultant",
    "leader",
    "specialist",
    "analyst",
    "architect",
    "assistant",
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
    "支社",
    "部門",
    "統括",
    # 「渋谷店」のような店舗。店舗の名刺では部署にあたる
    # （「店長」は「長」で終わるので部署の語にならない）
    "店",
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

# 役職・部署の行を語に分ける区切り（OCR-22）。全角の ／ ｜ は NFKC で半角になる
_WORD_SEPARATOR = re.compile(r"[\s/|・]+")
# 区切りとして切り落とす文字（部署と役職に分けたときの両端）
_SEPARATOR_CHARS = " /|・"
# 語の末尾にあっても判定に使わない記号（"Manager," → "Manager"）
_WORD_TRAILING = ",:;"
# 連絡先の行（OCR-21）。役職・部署の判定に使わない
_CONTACT_LINE = re.compile(r"@|〒|http|www", re.IGNORECASE)
# 文章の行（キャッチコピーなど）の目印。部署の名前に助詞の「を」「が」は入らない（OCR-26）
_SENTENCE_MARKERS = ("を", "が")
_LATIN = re.compile(r"[A-Za-z]")
# 続きの行とみなす文字の高さの上限（前の行の何倍まで）。氏名は大きく印刷されるので、
# 役職のすぐ下の氏名の行をつながないための目安（OCR-27）
_CONTINUATION_HEIGHT_RATIO = 1.3

_NAME_EXCLUDED = re.compile(r"\d|@|〒|http|www", re.IGNORECASE)
_NAME_MIN_CHARS = 2
_NAME_MAX_CHARS = 20


@dataclass(frozen=True)
class _Line:
    """正規化した 1 行。index は上から何番目か（項目に使ったかどうかの記録に使う）。"""

    index: int
    text: str
    height: int
    # 下の行を続きとしてつないでよいか（OCR-27）。会社名の行から分けた部分は False
    joinable: bool = True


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

    company: str | None = None
    rest = normalized
    company_line = next((line for line in normalized if _is_company(line.text)), None)
    if company_line is not None:
        # 会社名の後ろに部署・役職があれば分け、後ろの部分を部署・役職の判定に回す（OCR-28）
        company, remainder = _split_company_line(company_line.text)
        if remainder is None:
            used.add(company_line.index)
        else:
            rest = [
                _Line(line.index, remainder, line.height, joinable=False)
                if line is company_line
                else line
                for line in normalized
            ]

    department, job_title = _find_department_and_title(rest, used)
    if company_line is not None:
        # 分けた後ろの部分が部署・役職に使われなかったときも、氏名にはしない（OCR-28）
        used.add(company_line.index)
    name = _find_name(normalized, used)

    return CardOcrDraft(
        name=name,
        company=company,
        department=department,
        job_title=job_title,
        phone=phone,
        email=email,
        lines=[line.text for line in normalized],
    )


def _normalize(lines: list[OcrLine]) -> list[_Line]:
    """上から順に並べ、NFKC で正規化し、空の行を捨てる（OCR-15）。

    NFKC について（docs/15-card-ocr.md §5.1）:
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

    phonenumbers について（docs/15-card-ocr.md §5.2）:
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
    word = word.rstrip(_WORD_TRAILING)
    return word.endswith(_TITLE_SUFFIXES) or word.lower().endswith(_TITLE_SUFFIXES_EN)


def _is_department_word(word: str) -> bool:
    word = word.rstrip(_WORD_TRAILING)
    return word.endswith(_DEPARTMENT_SUFFIXES) or word.lower().endswith(_DEPARTMENT_SUFFIXES_EN)


@dataclass(frozen=True)
class _Word:
    """行の中の 1 語と、その語が行の何文字目から始まるか。"""

    text: str
    start: int


def _words(text: str) -> list[_Word]:
    """行を区切り（空白・/・|・・）で語に分ける。各語の開始位置も持つ（OCR-22）。

    開始位置を持つ理由:
        部署と役職に分けるとき、語をつなぎ直さずに元の行から切り出すため。
        "マーケティング・コミュニケーション部" の「・」を空白に変えないようにする。
    """
    words: list[_Word] = []
    position = 0
    for piece in _WORD_SEPARATOR.split(text):
        if piece:
            start = text.index(piece, position)
            words.append(_Word(piece, start))
            position = start + len(piece)
    return words


def _is_contact_line(text: str) -> bool:
    """メール・郵便番号・URL・電話番号の候補を含む行（OCR-21）。

    「代表 03-1234-5678」の「代表」は電話番号のラベルで、役職ではない。
    連絡先の行は役職・部署の判定から外す。
    """
    return bool(_CONTACT_LINE.search(text) or _PHONE_CANDIDATE.search(text))


def _is_named_department(word: str) -> bool:
    """部署の語のうち、語尾の前に名前があるもの（"営業部"・"技術グループ"）。

    語尾そのもの（"グループ"・"チーム"・"部"）だけの語は除く。
    "グループリーダー" を "グループ" と "リーダー" に分けないため。
    """
    word = word.rstrip(_WORD_TRAILING)
    return any(word.endswith(suffix) and len(word) > len(suffix) for suffix in _DEPARTMENT_SUFFIXES)


def _split_inside(word: str) -> int | None:
    """空白の無い語の中で、部署と役職の境目を探す（OCR-25 の 1）。無ければ None。

    "営業部部長" なら 3（"営業部" と "部長" の間）を返す。
    境目は、前が名前のある部署の語（_is_named_department）で、後ろが役職の語になり、
    その役職の語がそれ以上分けられない位置。そのうち、いちばん前の位置を選ぶ。
        "営業本部本部長"         → "営業本部" と "本部長"
        "東日本営業部営業課課長" → "東日本営業部営業課" と "課長"
                                   （"営業課課長" はまだ分けられるので、その前では分けない）
        "技術部グループリーダー" → "技術部" と "グループリーダー"
                                   （"グループ" は語尾だけなので "グループリーダー" は分けられない）

    後ろが「長」で始まる位置で分けない理由:
        「長」は必ず「〜長」の語尾で、役職の始まりにならない。"営業部長" を
        "営業部" と "長" に分けると、「営業部長」という 1 つの役職が壊れる。
    """
    for cut in range(1, len(word)):
        rest = word[cut:]
        if rest.startswith("長"):
            continue
        if (
            _is_named_department(word[:cut])
            and _is_title_word(rest)
            and _split_inside(rest) is None
        ):
            return cut
    return None


def _split_title_line(text: str, words: list[_Word], title_at: int) -> tuple[str | None, str]:
    """役職の語を含む行を、(部署, 役職) に分ける（OCR-25）。分けなければ (None, 行全体)。"""
    title_word = words[title_at]
    if title_at < len(words) - 1 and _is_department_word(words[-1].text):
        # 役職が先・部署が後（OCR-25 の 0）。"部長 営業部"・"Manager, Sales Department"
        cut = title_word.start + len(title_word.text)
        return (
            text[cut:].lstrip(_SEPARATOR_CHARS + _WORD_TRAILING),
            text[:cut].rstrip(_SEPARATOR_CHARS + _WORD_TRAILING),
        )
    inside = _split_inside(title_word.text)
    if inside is not None:
        cut = title_word.start + inside
    elif title_at > 0 and _is_department_word(words[title_at - 1].text):
        cut = title_word.start
    else:
        return None, text
    return text[:cut].rstrip(_SEPARATOR_CHARS), text[cut:].lstrip(_SEPARATOR_CHARS)


def _split_company_line(text: str) -> tuple[str, str | None]:
    """会社名の行を、(会社名, 後ろの部署・役職) に分ける（OCR-28）。分けなければ (行全体, None)。

    "株式会社サンプル 営業部" のように、会社名と部署を 1 行に印刷する名刺がある。
    分けないと、部署が会社名に入って部署が空になる。

    目印（株式会社など）だけの語の直後の語を分ける対象にしない理由:
        "株式会社 サンプル技術研究所" の "サンプル技術研究所" は社名で、部署ではない。
        目印が単独の語なら、社名は次の語に続いている。

    英語の社名の行を分けない理由:
        "Sample Co., Ltd. Sales Department" の部署は "Sales Department" だが、
        どこから部署が始まるかを語尾だけでは決められない（"Sales" は部署の語ではない）。
    """
    words = _words(text)
    marker_at = next(
        (i for i, word in enumerate(words) if any(m in word.text for m in _COMPANY_MARKERS)),
        None,
    )
    if marker_at is None:
        return text, None
    first = marker_at + 2 if words[marker_at].text in _COMPANY_MARKERS else marker_at + 1
    for word in words[first:]:
        if _is_department_word(word.text) or _is_title_word(word.text):
            return text[: word.start].rstrip(_SEPARATOR_CHARS), text[word.start :]
    return text, None


def _is_sentence(text: str) -> bool:
    """助詞の「を」「が」を含む行は文章（キャッチコピーなど）とみなす（OCR-26）。"""
    return any(marker in text for marker in _SENTENCE_MARKERS)


def _same_script(a: str, b: str) -> bool:
    """両方とも英字を含む、または両方とも含まない（OCR-27）。

    日英併記の名刺では、"部長" の下に "Sales Manager" のような英語の行が続く。
    つなぐと "部長 Sales Manager" になるので、英字の有無が違う行はつながない。
    """
    return bool(_LATIN.search(a)) == bool(_LATIN.search(b))


@dataclass
class _Block:
    """見つけた部署（または役職）と、続きの行をつなげられるかの記録（OCR-27）。"""

    text: str
    last: _Line  # 最後に使った行
    open: bool  # すぐ下の行をつなげてよいか

    def continues(self, line: _Line) -> bool:
        """line が、つないでよい続きの行か（OCR-27）。

        すぐ下（間に他の行が無い）で、英字の有無が同じで、文字が大きすぎない行。
        """
        return (
            self.open
            and self.last.joinable
            and line.index == self.last.index + 1
            and _same_script(self.last.text, line.text)
            and line.height <= self.last.height * _CONTINUATION_HEIGHT_RATIO
        )

    def extend(self, line: _Line, text: str, *, open: bool) -> None:
        self.text = f"{self.text} {text}"
        self.last = line
        self.open = open


def _find_department_and_title(lines: list[_Line], used: set[int]) -> tuple[str | None, str | None]:
    """部署と役職を探す。使った行は used に加える（docs/specs/card-ocr.md §5.4）。

    1 行に両方がある名刺（"営業部 部長"・"営業部部長"・"部長 営業部"）も多いので、
    語に分けて判定する（OCR-16）。
        役職の語を含む行 … 部署と役職の境目があれば分ける（_split_title_line）。
                           無ければ行全体を役職とする（"Sales Manager" のように、
                           役職の語の前の語も役職の一部であることが多いため）
        役職の語を含まない行 … 最後の語が部署の語なら、行全体を部署とする

    最後の語で部署を判定する理由（OCR-26）:
        「部」で終わる語を 1 つでも含む行を部署にすると、"阿部 太郎" が部署になり、
        氏名が空になったり、別の行が氏名に選ばれたりする。部署の行は
        "営業本部 第一営業部" のように部署の語で終わるので、最後の語を見れば足りる。

    複数行のつなぎ（OCR-27）:
        "営業本部" の下に "第一営業部"、"執行役員" の下に "営業本部長" のように、
        部署や役職を 2 行に分けて印刷する名刺がある。すぐ下の行が続きならつなぐ。
        部署と役職を分けた行（"第一営業部 課長"）の後は、部署も役職もそこで閉じる。
    """
    department: _Block | None = None
    title: _Block | None = None
    for line in lines:
        if line.index in used or _is_contact_line(line.text):
            continue
        words = _words(line.text)
        if not words:
            continue
        title_at = next((i for i, word in enumerate(words) if _is_title_word(word.text)), None)

        if title_at is not None:
            line_department, line_title = _split_title_line(line.text, words, title_at)
            if title is None:
                if line_department is not None and department is not None:
                    if department.continues(line):
                        department.extend(line, line_department, open=False)
                    else:
                        # 部署はもう見つかっていて、続きでもない（OCR-25）。行全体を役職とする
                        line_title = line.text
                elif line_department is not None:
                    department = _Block(line_department, line, open=False)
                title = _Block(line_title, line, open=line_department is None)
                used.add(line.index)
            elif line_department is None and title.continues(line):
                title.extend(line, line.text, open=True)
                used.add(line.index)
        elif _is_department_word(words[-1].text) and not _is_sentence(line.text):
            if department is None:
                department = _Block(line.text, line, open=True)
                used.add(line.index)
            elif department.continues(line):
                department.extend(line, line.text, open=True)
                used.add(line.index)
    return (
        department.text if department is not None else None,
        title.text if title is not None else None,
    )


def _find_name(lines: list[_Line], used: set[int]) -> str | None:
    """残った行のうち、文字がいちばん大きい行を氏名とする。

    名刺では氏名をいちばん大きく印刷する慣習があるため（docs/15-card-ocr.md §5）。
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
