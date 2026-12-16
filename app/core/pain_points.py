"""会話の要約から、相手が抱えている課題を抜き出す（Ollama で動かすローカル LLM）。

仕様は docs/specs/pain-points.md、理由は docs/19-pain-points.md。

材料を文字起こしではなく要約にしている理由（PAIN-02）:
    要約はすでに「相手の課題・検討の状況・次にすること」を中心に 5 行ほどに
    まとめてある（SUM-08）。5 行を読むだけなら問い合わせは 1 回で、CPU でも短く済む。
    文字起こしから抜き出すと、要約と同じように分割して読む必要があり、
    会話 1 件ごとに数分〜十数分の処理が増える。
    その代わり、要約に入らなかった細かい課題は拾えない。

テキストを外部の API に送らない（PAIN-01）:
    要約も会話の中身（第三者の発言）なので、要約と同じく自分たちの Ollama にだけ渡す。

FastAPI にも DB にも依存させない:
    「この要約から課題を抜き出す」だけを行う。要約の取得と保存は
    ジョブ（app/workers/tasks/pain_points.py）の仕事。
"""

import logging
import re

from app.core import ollama
from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)

# 1 つの会話から保存する課題の上限（PAIN-05）。
# 要約が 5 行ほどなので、それ以上の課題が正しく出てくることはまず無い
MAX_PAIN_POINTS = 5

# 1 件の長さの上限（文字。PAIN-11）。
# DB の列（app/models/pain_point.py の text）はこの値を長さに使う。
# 値をこちらに置くのは、このモジュールを DB に依存させないため（モデルの側から参照する）
MAX_PAIN_POINT_CHARS = 100

# 生成の設定（PAIN-04）。
#   temperature を低くする … 同じ要約からは毎回だいたい同じ課題が出るようにする
#   num_predict           … 出力の上限（トークン）。短い 1 文を 5 行なら十分
#   num_ctx               … 一度に読める長さ（トークン）。読むのは 5 行ほどの要約と指示だけなので、
#                            要約（4096）より狭くする。CPU ではここを広げるほど遅くなる
_TEMPERATURE = 0.2
_NUM_PREDICT = 200
_NUM_CTX = 2048

_SYSTEM_PROMPT = "あなたは商談の記録を整理するアシスタントです。日本語で簡潔に答えます。"

# 指示を箇条書きで並べている理由は要約と同じ（小さいモデルは短い指示の列の方が従いやすい）。
#
# 「こちらの提案、検討の状況、次にすること（宿題）は書かない」を独立した行にしている理由（PAIN-08）:
#   要約には「検討の状況」と「次にすること」も入っている。何も言わないと、
#   「見積もりを送る」のような、こちらの宿題まで課題として出てくる。
#   検討の状況は実機で混ざった（「管理システムの導入を検討中」が課題として出た。
#   docs/19-pain-points.md §6）ので、例を添えて名指しする
#
# 「なし」とだけ出させる理由（PAIN-10）:
#   課題の無い会話でも、モデルは何かを書こうとする。
#   決まった言葉で答えさせると、整える側で 0 件と判断しやすい
_USER_PROMPT_TEMPLATE = """次の商談の要約から、相手（商談の相手先）が抱えている
課題や困りごとだけを抜き出してください。

条件:
- 1 行に 1 つ、「- 」で始める短い 1 文にする（例: 「- 在庫管理が手作業」）
- 5 行以内
- こちらの提案、検討の状況（「〜を検討中」）、次にすること（宿題）は書かない
- 要約に書かれていないことは書かない（推測で補わない）
- 課題が書かれていなければ「なし」とだけ出力する
- 前置きや説明は書かない

要約:
{summary}"""

# 箇条書きとして扱う行の始まり（PAIN-11）。
# 要約の整え方（app/core/summarize.py の _BULLET_MARKS）と同じ記号を受け付ける
_BULLET_MARKS = ("- ", "-", "* ", "*", "・", "•")

# 番号付きの一覧（「1. 」「2) 」「３．」など）。
# 「- で始める」と指示しても、モデルは番号を振って返すことがある
_NUMBERED = re.compile(r"^[0-9０-９]+[.)．）]\s*")

# 要約の書き方を引きずった見出し（「相手の課題: 」「課題：」）。
# 要約の行をそのまま写してくると、見出しまで付いてくる
_LABEL = re.compile(r"^(相手の)?課題\s*[:：]\s*")

# 「課題が無い」ことを表す本文（PAIN-10）。指示では「なし」とだけ書かせるが、
# 「課題なし」「該当なし」「特にない」「要約には課題が書かれていません」のように言い換えてくる。
#
# 行全体と照らし合わせる（fullmatch）理由:
#   文末だけで判断すると、「予算がありません」「人が集まらない」のような
#   本物の課題まで消える。「ない」「ありません」の前に何も無いか、
#   あっても「課題（は/が）」「該当」だけのときに限って「課題が無い」と読む
_NONE_STATEMENT = re.compile(
    r"(?:.*(?:課題|該当)(?:は|が|も)?)?(?:特に)?"
    r"(?:なし|無し|ない|無い|ありません|見当たりません|書かれていません|記載されていません)"
    r"(?:です)?"
)

# 括弧の補足（「なし（課題の記載なし）」の後ろの部分）。「課題が無い」かを見るときだけ外す
_PARENTHETICAL = re.compile(r"（[^）]*）|\([^)]*\)")

# 罫線（Markdown の水平線 ---・***・===）。箇条書きの記号と同じ文字なので、先に捨てる
_RULE_LINE = re.compile(r"^[-*=_\s]+$")

# 検討の状況を表す行の終わり（PAIN-08）。
# 「管理システムの導入を検討中」は相手の状況であって、困りごとではない。
# プロンプトで「書かない」と指示しても qwen2.5:3b は出してきた（docs/19-pain-points.md §6）ので、
# 整える側でも捨てる。言い回しが決まっているので、文末だけで見分けられる
_CONSIDERING_ENDINGS = ("検討中", "検討している", "検討しています")


def parse_pain_points(text: str) -> list[str]:
    """モデルの出力から課題の一覧を取り出して整える（PAIN-11）。

    なぜ要るか:
        小さいモデルは指示に完全には従わない。前置きを付けたり、
        番号を振ったり、「なし」を「特になし」と言い換えたりする。
        そのまま保存すると、課題でないものが課題として残る。

    箇条書きが 1 行も無い場合は 0 件にする:
        要約（SUM-09）は「空にしない」ために先頭の行を使うが、課題では使わない。
        箇条書きでない出力の多くは「この要約には課題が書かれていません」のような
        説明文で、それを課題として保存してしまうため。
    """
    points: list[str] = []
    for raw_line in text.splitlines():
        # Markdown の太字（**課題**・__採用__）を外す。残すと見出しが外れず、
        # 「**相手の課題:**」が「*」の箇条書きとして読まれる
        line = raw_line.strip().replace("**", "").replace("__", "")
        if _RULE_LINE.match(line):
            continue
        body = _bullet_body(line)
        if body is None:
            continue
        body = _LABEL.sub("", body).rstrip("。．. ").strip()
        if not body or _is_none_statement(body):
            continue
        if body.endswith(_CONSIDERING_ENDINGS):
            continue
        body = body[:MAX_PAIN_POINT_CHARS]
        # 同じ課題が重なって出てくることがある（言い直し）。1 件にする
        if body in points:
            continue
        points.append(body)
        if len(points) >= MAX_PAIN_POINTS:
            break
    return points


def _is_none_statement(body: str) -> bool:
    """「課題が無い」ことを言っているだけの行かどうか（PAIN-10）。"""
    return _NONE_STATEMENT.fullmatch(_PARENTHETICAL.sub("", body).strip()) is not None


def _bullet_body(line: str) -> str | None:
    """箇条書きの行なら記号を外した本文を、そうでなければ None を返す。"""
    numbered = _NUMBERED.match(line)
    if numbered:
        return line[numbered.end() :].strip()
    for mark in _BULLET_MARKS:
        if line.startswith(mark):
            return line[len(mark) :].strip()
    return None


def extract_pain_points_from_summary(
    summary: str, *, settings: Settings | None = None
) -> list[str]:
    """要約から相手の課題を抜き出して返す（0〜5 件）。

    Ollama に繋がらない・モデルが無い場合:
        ollama.OllamaError をそのまま外に出す（PAIN-18）。
        空の一覧を返すと「課題が無かった」と区別できず、0 件で保存されてしまう。

    ログに本文を出さない理由:
        要約も課題も会話の中身（第三者の発言）なので、残す場所を増やさない。
        長さと件数だけを出す（PAIN-19）。
    """
    settings = settings or get_settings()
    logger.info("課題を抜き出します: model=%s / 要約 %d 文字", settings.summary_model, len(summary))
    content = ollama.chat(
        _USER_PROMPT_TEMPLATE.format(summary=summary),
        settings,
        system=_SYSTEM_PROMPT,
        num_ctx=_NUM_CTX,
        num_predict=_NUM_PREDICT,
        temperature=_TEMPERATURE,
    )
    points = parse_pain_points(content)
    logger.info("課題を抜き出しました: %d 件", len(points))
    return points
