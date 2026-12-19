"""会話をもとに、お礼メールの文面を作る（docs/specs/draft-message.md）。

仕様は docs/specs/draft-message.md §4、理由は docs/21-draft-message.md。

保存しない:
    作った文面は DB にも Redis にも残さず、リクエストの応答として返すだけ（MSG-03）。
    そのため、要約や課題の抽出と違ってジョブにしていない。
    ジョブにすると結果を Redis に置くことになり、「保存しない」と矛盾する。

FastAPI にも DB にも依存させない:
    「この材料から文面を作る」だけを行う。会話記録と名刺を読むのは route の仕事。
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from app.core.card_export import JST
from app.core.config import Settings, get_settings
from app.core.ollama import chat

logger = logging.getLogger(__name__)

# 一度に読ませる長さ（トークン）。材料は要約（数百文字）と名刺の項目だけなので小さくてよい
_NUM_CTX = 2048

# 出力の上限（トークン）。件名 1 行 + 本文 10 行ほどを想定し、
# 要約（400）より多めにする。メールの本文は箇条書きより長くなる
_NUM_PREDICT = 600


class DraftPurpose(StrEnum):
    """文面の目的（MSG-05）。

    StrEnum にしている理由:
        API の入力（文字列）としてそのまま検証でき、
        プロンプトを組み立てるときに辞書のキーとしても使える。

    値を英語にしている理由:
        API の値はフロントのコードにそのまま出てくるため。
        画面に出す日本語のラベルはフロント側で持つ。
    """

    THANKS = "thanks"
    MEETING = "meeting"
    MATERIAL = "material"


# 目的ごとの「結び」の指示（MSG-12）。
# ここを目的ごとに分けないと、どの目的でも同じお礼の文面になる
_PURPOSE_INSTRUCTIONS = {
    DraftPurpose.THANKS: "名刺交換と会話のお礼を伝えて締めくくる。次の約束は書かない。",
    DraftPurpose.MEETING: (
        "あらためて打ち合わせの時間をもらえないかを依頼して締めくくる。"
        "日時は指定せず、相手の都合を尋ねる形にする。"
    ),
    DraftPurpose.MATERIAL: (
        "話に出た内容に関する資料を送る旨を書いて締めくくる。"
        "資料の中身は具体的に書かない（まだ無いため）。"
    ),
}

# 件名が取り出せなかったときの既定（MSG-13）。
# 空の件名を返すと、利用者が気づかずに件名なしで送ってしまう
_DEFAULT_SUBJECTS = {
    DraftPurpose.THANKS: "先日はありがとうございました",
    DraftPurpose.MEETING: "打ち合わせのお願い",
    DraftPurpose.MATERIAL: "資料送付のご案内",
}

# 手紙の書式の語（MSG-20）。メールでは使わないので、出力に混ざったら落とす。
#
# プロンプトで「使わない」と指示しても守られなかったため、出力でも落とす
# （docs/21-draft-message.md §6）。
#
# 頭語と結語で扱いを分ける理由:
#   結語（敬具）は 1 行で置かれるので、その行を落とせばよい。
#   頭語（拝啓）は「拝啓 時下ますますご清栄の…」と時候の挨拶に続くことが多く、
#   語だけ消すと手紙そのままの一文が残る。頭語で始まる行は、行ごと落とす。
_LETTER_OPENINGS = ("拝啓", "謹啓")
_LETTER_CLOSINGS = ("敬具", "草々", "かしこ", "敬白")

# 宛名らしい行を探す範囲（行数）。
#
# 先頭の 1 行だけを見ない理由（セルフレビューで見つけた）:
#   モデルが「拝啓 …」を先頭に置くと、宛名はその下の行になる。
#   1 行目だけを見て諦めると、宛名を足したうえにモデルの宛名が残り、
#   宛名が 2 つ並ぶ文面になる。
_SALUTATION_SEARCH_LINES = 3

_SYSTEM_PROMPT = (
    "あなたは営業担当者の文面を整えるアシスタントです。日本語のビジネスメールを書きます。"
)

_PROMPT_TEMPLATE = """次の商談のあとに送るメールの下書きを作ってください。

相手:
- 氏名: {name}
- 会社名: {company}
- 会った日: {met_at}

会話の要約:
{summary}

条件:
- {purpose_instruction}
- 宛名、あいさつ、会話の内容への言及、結び の順に書く
- 宛名は「会社名 + 氏名 + 様」とする（会社名が（不明）のときは氏名だけにする）
- 要約に書かれていないことは書かない（推測で補わない）
- 署名（差出人の氏名・会社・連絡先）は書かない
- 手紙の書式（拝啓・敬具・時候の挨拶）は使わない。メールの文面にする
- 本文は 10 行以内に収める

次の形式で出力してください。説明や前置きは書かないでください。
件名: <件名を 1 行>
本文:
<本文>"""


@dataclass(frozen=True)
class DraftMessage:
    """作った文面。保存はしない（MSG-03）。"""

    subject: str
    body: str


def format_met_at(met_at: datetime) -> str:
    """会った日を、文面に入れる形（日本時間の年月日）にする。

    日本時間に直す理由:
        met_at は timezone 付きで保存されており、UTC で返ることがある。
        そのまま日付だけを取ると、夜に会った場合に前日になる。
        CSV の書き出し（app/core/card_export.py）と同じ JST を使う。

    strftime を使わず f-string で組み立てる理由（実機で分かった）:
        最初は strftime("%Y年%-m月%-d日") と書いていた。
        %-m・%-d（ゼロ埋めなし）は glibc の拡張で、Windows の strftime には無く、
        ValueError: Invalid format string になる。
        開発環境（Linux）と CI（Linux）では通るため、Windows で動かすまで気づけなかった。
        alembic.ini に日本語を書けないのと同じ、OS によって結果が変わる書き方。
    """
    local = met_at.astimezone(JST)
    return f"{local.year}年{local.month}月{local.day}日"


def build_prompt(
    *, name: str, company: str | None, met_at: datetime, summary: str, purpose: DraftPurpose
) -> str:
    """モデルに渡す指示を組み立てる（MSG-09）。

    会社名が空のときに「（不明）」と入れる理由:
        項目ごと落とすと、モデルが会社名を作り話で埋めることがある。
        「分からない」と明示した方が、触れずに書いてくれる。
    """
    return _PROMPT_TEMPLATE.format(
        name=name,
        company=company or "（不明）",
        met_at=format_met_at(met_at),
        summary=summary,
        purpose_instruction=_PURPOSE_INSTRUCTIONS[purpose],
    )


def parse_draft(
    text: str,
    purpose: DraftPurpose,
    *,
    name: str | None = None,
    company: str | None = None,
) -> DraftMessage:
    """モデルの出力から件名と本文を取り出す（MSG-13・MSG-14）。

    なぜ関数に分けるか:
        小さいモデルは指示に完全には従わない（#26・#29 で分かった性質）。
        「件名:」を付け忘れたり、``` で囲んだり、前置きを書いたりする。
        そのまま返すと、件名が空のメールや、記号混じりの本文になる。

    件名が取れないとき:
        目的ごとの既定の件名を使い、出力の全体を本文として扱う。
        空で返すより、利用者が直せる形で返す方がよい。
    """
    cleaned = _strip_decorations(text)

    subject = ""
    body_lines: list[str] = []
    in_body = False
    for raw_line in cleaned.splitlines():
        line = raw_line.rstrip()
        if not in_body and _label_of(line) == "件名":
            subject = _value_of(line)
            continue
        if not in_body and _label_of(line) == "本文":
            in_body = True
            # 「本文: ここから」と 1 行に書かれる場合がある
            first = _value_of(line)
            if first:
                body_lines.append(first)
            continue
        if in_body:
            body_lines.append(line)

    body = "\n".join(body_lines).strip()
    if not body:
        # 「本文:」が無かった場合。件名の行だけを落として残りを本文にする
        body = "\n".join(
            line for line in cleaned.splitlines() if _label_of(line.rstrip()) != "件名"
        ).strip()

    body = _strip_letter_words(body)
    if name:
        body = ensure_salutation(body, name=name, company=company)

    return DraftMessage(subject=subject or _DEFAULT_SUBJECTS[purpose], body=body)


def ensure_salutation(body: str, *, name: str, company: str | None) -> str:
    """本文の先頭を「会社名 氏名様」にそろえる（MSG-19）。

    コードで直す理由（実機で分かった）:
        プロンプトに「宛名は会社名 + 氏名 + 様」と書いても、
        7B のモデルは「山田様」「山田太郎様」とだけ書くことが多かった。
        完了条件（相手の氏名・会社名が文面に反映される）に関わるので、
        モデルの出来に任せず、こちらで整える。

    置き換えか、足すかの判断:
        先頭の行が宛名らしい（氏名を含み「様」で終わる）なら置き換える。
        そうでなければ、宛名の行を足す。
        「らしさ」で見るのは、モデルが「山田様」「山田 太郎 様」など
        いろいろな書き方をするため。
    """
    salutation = f"{company} {name}様" if company else f"{name}様"
    lines = body.splitlines()
    seen = 0
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.endswith("様") and _looks_like_name(stripped, name):
            lines[index] = salutation
            return "\n".join(lines)
        seen += 1
        if seen >= _SALUTATION_SEARCH_LINES:
            break
    return salutation + "\n\n" + body.lstrip("\n")


def _looks_like_name(line: str, name: str) -> bool:
    """その行が、この相手への宛名らしいか。

    氏名をそのまま含む場合と、姓だけを書いている場合（「山田様」）の両方を見る。
    姓は、氏名の空白より前（「山田 太郎」→「山田」）か、先頭の 2 文字とする。
    """
    if name in line:
        return True
    family = name.split()[0] if " " in name or "　" in name else name[:2]
    return bool(family) and family in line


def _strip_letter_words(body: str) -> str:
    """手紙の書式の行を落とす（MSG-20）。

    結語（敬具など）はその語だけの行、頭語（拝啓など）は
    時候の挨拶を含む行ごと落とす（上の定数のコメントを参照）。
    """
    kept = []
    for line in body.splitlines():
        stripped = line.strip()
        if stripped in _LETTER_CLOSINGS:
            continue
        if stripped.startswith(_LETTER_OPENINGS):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _strip_decorations(text: str) -> str:
    """モデルが付けた囲みを落とす（MSG-14）。

    ``` で囲む・** で強調するのは、画面にそのまま出すと記号が見えてしまう。
    メールの本文として使うものなので、文字だけにする。
    """
    lines = [line for line in text.splitlines() if not line.strip().startswith("```")]
    return "\n".join(lines).replace("**", "")


def _label_of(line: str) -> str:
    """「件名: ...」のような行から、ラベルの部分（件名）を返す。無ければ空文字。"""
    for separator in (":", "："):
        if separator in line:
            return line.split(separator, 1)[0].strip("-*　 ")
    return ""


def _value_of(line: str) -> str:
    """「件名: ...」のような行から、値の部分を返す。"""
    for separator in (":", "："):
        if separator in line:
            return line.split(separator, 1)[1].strip()
    return ""


def draft_message(
    *,
    name: str,
    company: str | None,
    met_at: datetime,
    summary: str,
    purpose: DraftPurpose,
    settings: Settings | None = None,
) -> DraftMessage:
    """会話の材料から、メールの下書きを作って返す。

    ログに本文を出さない理由:
        会話の内容と相手の氏名が入るので、残す場所を増やさない。
        目的と長さだけを出す（JOB-11 と同じ考え方）。
    """
    settings = settings or get_settings()
    prompt = build_prompt(
        name=name, company=company, met_at=met_at, summary=summary, purpose=purpose
    )

    logger.info("文面を作ります: model=%s / 目的=%s", settings.summary_model, purpose.value)
    content = chat(
        prompt,
        settings,
        num_ctx=_NUM_CTX,
        num_predict=_NUM_PREDICT,
        system=_SYSTEM_PROMPT,
    )
    draft = parse_draft(content, purpose, name=name, company=company)
    logger.info(
        "文面ができました: 件名 %d 文字 / 本文 %d 文字", len(draft.subject), len(draft.body)
    )
    return draft
