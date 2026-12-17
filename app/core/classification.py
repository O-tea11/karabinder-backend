"""会話の要約から、業界とタグを推定する（docs/specs/auto-tagging.md）。

仕様は docs/specs/auto-tagging.md §3・§4、理由は docs/19-auto-tagging.md。

入力を要約にしている理由（ATG-01）:
    文字起こしの全文ではなく、要約（数行）を入力にする。
    判断に要るのは「何の話だったか」で、全文を読ませると
    その分だけ時間がかかるうえ、冒頭に引きずられやすい（#26 で分かった性質）。

FastAPI にも DB にも依存させない:
    「この要約から業界とタグを選ぶ」だけを行う。保存は worker の仕事
    （app/workers/tasks/classify.py）。
"""

import logging
from dataclasses import dataclass

from app.core.config import Settings, get_settings
from app.core.ollama import chat
from app.schemas.tag import normalize_tag_name

logger = logging.getLogger(__name__)

# 業界の候補（ATG-05）。この中の 1 つか、該当なし（None）のどちらかになる。
#
# 候補を決め打ちにしている理由:
#   自由記述にすると「製造業 / 製造 / メーカー」と表記が揺れ、
#   業界での絞り込みが使い物にならない（docs/19-auto-tagging.md §3）。
#   増やすときはここと仕様書（ATG-05）の両方を直す。
INDUSTRIES = (
    "製造",
    "IT・通信",
    "建設・不動産",
    "卸売・小売",
    "金融・保険",
    "医療・福祉",
    "運輸・物流",
    "教育",
    "飲食・宿泊",
    "公共・団体",
    "その他",
)

# 自動で付けるタグの数の上限（ATG-08）。
# 多すぎると一覧が埋まり、「絞り込みのためのタグ」として使えなくなる
MAX_AUTO_TAGS = 5

# タグの名前の長さの上限（tags.md TAG-08）。
# ここで落としておかないと、INSERT で varchar(50) に入らず 500 になる
TAG_NAME_MAX_LENGTH = 50

# 一度に読ませる長さ（トークン）。入力は要約（数百文字）だけなので小さくてよい。
# CPU では広いほど遅くなる
_NUM_CTX = 2048

# 出力は 2 行だけなので、生成の上限も小さくする（既定の 400 は要約向け）
_NUM_PREDICT = 120

# 「その他」と「不明」を混ぜない理由（実機で分かった）:
#   最初は「どれにも当てはまらない場合は 不明」とだけ書いていた。
#   候補に「その他」もあるため逃げ道が 2 つになり、
#   業界が読み取れない要約でも、それらしい具体的な業界（製造 など）が選ばれた。
#   「読み取れない＝不明（空にする）」「一覧に無い＝その他」と役割を分けて指示する。

# モデルが「該当なし」を表すときに書く言葉。
# 「不明」と指示しているが、小さいモデルは「なし」「特になし」とも書くので、
# どれも「該当なし」として扱う
_UNKNOWN_WORDS = ("不明", "なし", "無し", "特になし", "該当なし", "none", "unknown", "-", "—")

# タグの区切り。
#
# 「・」を入れていない理由:
#   業界の候補（IT・通信）のように、日本語では「・」が語の一部になる。
#   区切りに含めると「在庫管理・見積もり」を分けられる代わりに、
#   「IT・通信」のようなタグを 2 つに割ってしまう
_TAG_SEPARATORS = (",", "，", "、")

_PROMPT_TEMPLATE = """次は、商談の記録の要約です。この会社に付ける業界とタグを選んでください。

業界は次の中から 1 つだけ選びます。
{industries}

業界の選び方:
- 要約から業界が読み取れない場合は「不明」と書く（推測で選ばない）
- 業界は分かるが一覧に無い場合だけ「その他」を選ぶ

タグは、あとで名刺を探すための短い言葉です。
要約に出てくる話題から 1 個以上 {max_tags} 個以内で選びます。
- 要約に書かれていることだけを使う（推測で補わない）
- 1 つは 10 文字程度までの短い言葉にする（例: 在庫管理、見積もり提出、再訪問）
- 会社名や人名はタグにしない（名刺の項目で探せるため）

次の 2 行だけを出力してください。説明や前置きは書かないでください。
業界: <選んだ業界、または 不明>
タグ: <タグをカンマ区切り。無ければ なし>

要約:
{summary}"""


@dataclass(frozen=True)
class Classification:
    """推定の結果。

    frozen=True にしている理由:
        呼び出し側（ジョブ）が書き換えないようにする。
        「モデルが返したもの」を表す値なので、後から足し引きしない。
    """

    industry: str | None
    tags: tuple[str, ...]


def parse_classification(text: str) -> Classification:
    """モデルの出力から、業界とタグを取り出す（ATG-06・ATG-09）。

    なぜ関数に分けるか:
        小さいモデルは指示に完全には従わない（#26 で分かった性質）。
        前置きを付けたり、候補に無い業界を書いたり、タグを 10 個並べたりする。
        そのまま保存すると、業界での絞り込みが表記の揺れで使えなくなるので、
        ここで捨てる・揃える。LLM を呼ばずにテストできる部分でもある（ATG-24）。

    行の頭を見て拾う理由:
        「業界: IT・通信」の形を指示しているが、「**業界**: IT・通信」や
        「- 業界：IT・通信」のように飾りが付くことがある。
        行の中に「業界」が出てきたら、その行の : から後ろを値として読む。
    """
    industry_value = _value_for(text, "業界")
    tags_value = _value_for(text, "タグ")

    # 候補に無い値は捨てる（ATG-06）。「製造業」「メーカー」などはここで落ちる
    industry = industry_value if industry_value in INDUSTRIES else None

    return Classification(industry=industry, tags=_parse_tags(tags_value))


def _value_for(text: str, label: str) -> str:
    """「<label>: <値>」の形の行から、値の部分を返す。無ければ空文字。"""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if label not in line:
            continue
        for separator in (":", "："):
            if separator in line:
                value = line.split(separator, 1)[1].strip()
                # 「**IT・通信**」のような強調の記号を落とす
                return value.strip("*　 ")
    return ""


def _parse_tags(value: str) -> tuple[str, ...]:
    """タグの行を、正規化したタグの並びにする（ATG-08・ATG-09）。"""
    if not value or value.strip().lower() in _UNKNOWN_WORDS:
        return ()

    separated = value
    for separator in _TAG_SEPARATORS:
        separated = separated.replace(separator, "\n")

    tags: list[str] = []
    for raw in separated.splitlines():
        # tags.md TAG-07 と同じ正規化を使う。
        # ここで独自に書くと、手動で付けたタグと別物になり、
        # 同じ名前のはずのタグが 2 つできる
        name = normalize_tag_name(raw.strip("*　 「」"))
        if not name or name.lower() in _UNKNOWN_WORDS:
            continue
        if len(name) > TAG_NAME_MAX_LENGTH:
            # 長すぎるものは切り詰めずに捨てる。
            # 途中で切ると意味の変わった言葉がタグとして残る
            logger.warning("タグが長すぎるので捨てます: %d 文字", len(name))
            continue
        if name not in tags:
            tags.append(name)
        if len(tags) >= MAX_AUTO_TAGS:
            break
    return tuple(tags)


def classify_summary(summary: str, *, settings: Settings | None = None) -> Classification:
    """要約から業界とタグを推定する。

    ログに本文を出さない理由:
        会話の中身（第三者の発言）なので、残す場所を増やさない。
        件数と、選んだ業界（候補のどれか）だけを出す。
    """
    settings = settings or get_settings()
    prompt = _PROMPT_TEMPLATE.format(
        industries=" / ".join(INDUSTRIES),
        max_tags=MAX_AUTO_TAGS,
        summary=summary,
    )

    logger.info(
        "タグと業界を推定します: model=%s / 要約 %d 文字", settings.summary_model, len(summary)
    )
    content = chat(prompt, settings, num_ctx=_NUM_CTX, num_predict=_NUM_PREDICT)
    result = parse_classification(content)
    logger.info(
        "推定しました: 業界=%s / タグ %d 個", result.industry or "（該当なし）", len(result.tags)
    )
    if not result.tags:
        # タグが 1 つも無いのは、仕様では許されるが（ATG-08）普通ではない。
        #
        # 警告にする理由（実機で分かった）:
        #   商談の要約には話題が 1 つはあるので、0 個は
        #   「モデルが指示に従えなかった」「出力の形が変わって拾えなかった」
        #   のどちらかを疑うべき状態。黙って 0 個で終わると、
        #   後から「そもそもタグが出ていなかった」ことに気づけない。
        #   本文は出さず、応答の行数だけを手がかりとして残す
        logger.warning(
            "タグが 1 つも選ばれませんでした（応答は %d 行）。"
            "プロンプトに従えていない可能性があります",
            len(content.splitlines()),
        )
    return result
