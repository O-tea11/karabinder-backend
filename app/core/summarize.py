"""文字起こしを要約する（Ollama で動かすローカル LLM）。

仕様は docs/specs/summary.md、理由は docs/15-summary.md。

テキストを外部の API に送らない:
    文字起こしには会話の相手（第三者）が話した内容がそのまま入る。
    クラウドの LLM に送ると、個人情報の第三者提供（外国にある第三者への提供を含む）
    の検討が必要になる。自分たちの機械で動かす LLM なら、その検討が要らない（SUM-01）。

Ollama を HTTP で呼ぶ理由:
    文字起こし（faster-whisper）はライブラリとして Python のプロセスに読み込むが、
    LLM は別のプロセス（Ollama）に任せて HTTP で呼ぶ。
    モデルの取得・更新・メモリの管理を Ollama に任せられ、
    worker のプロセスに数 GB のモデルを抱えずに済む（docs/15-summary.md §3）。

FastAPI にも DB にも依存させない:
    「このテキストを要約する」だけを行う。呼ぶのは worker
    （app/workers/tasks/summarize.py）で、文字起こしの取得と保存はそちらの仕事。
"""

import logging

import httpx

from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)

# 箇条書きの行数の上限（SUM-08）。
# 一覧（GET /cards/{id}/conversations）に出るものなので、ざっと読める長さに収める
MAX_BULLETS = 5

# 中間を省いたことを示す印（SUM-10）。
# 省いたと分かるようにしておかないと、モデルが前後をひと続きの会話として読んでしまう
ELLIPSIS = "\n…（中略）…\n"

# 生成の設定（SUM-07）。
#   temperature を低くする … 同じ文字起こしから毎回だいたい同じ要約が出るようにする。
#                            要約は創作ではないので、ばらつきは利点にならない
#   num_predict           … 出力の上限（トークン）。箇条書き 5 行なら十分で、
#                            モデルが延々と書き続けるのを防ぐ
#   num_ctx               … 一度に読める長さ（トークン）。CPU ではここを広げるほど遅くなるので、
#                            SUMMARY_MAX_INPUT_CHARS（既定 12000 文字）に指示と出力の分を
#                            足したものが収まる程度にする。
#                            日本語はおおよそ 1 文字 1 トークンなので 16384 とした
_TEMPERATURE = 0.2
_NUM_PREDICT = 400
_NUM_CTX = 16384

# 箇条書きとして扱う行の始まり（SUM-09）。
# モデルによって "- " だったり "・" だったりするので、どれも受け付けて "- " に揃える
_BULLET_MARKS = ("- ", "-", "* ", "*", "・", "•")

_SYSTEM_PROMPT = "あなたは商談の記録を整理するアシスタントです。日本語で簡潔に答えます。"

# 指示を箇条書きで並べている理由:
#   小さいモデルほど、長い説明文より短い指示の列の方が従いやすい。
#   「書かれていないことは書かない」は要約では特に重要なので、独立した行にする（SUM-11）
_USER_PROMPT_TEMPLATE = """次の会話の文字起こしを要約してください。

条件:
- 日本語の箇条書きで、3 行以上 5 行以内
- 各行は「- 」で始める
- 相手の課題、検討の状況、次にすることを中心に書く
- 文字起こしに書かれていないことは書かない（推測で補わない）
- 前置きや説明は書かず、箇条書きだけを出力する

文字起こし:
{transcript}"""


class SummarizationError(Exception):
    """要約を作れなかったことを表す（SUM-18）。

    例外にする理由:
        Ollama が起動していない・モデルが用意されていないといった状態は、
        直してから積み直せば成功する。ジョブを失敗（failed）にして
        気づけるようにするため、黙って空の要約を保存しない。
    """


def trim_transcript(transcript: str, max_chars: int) -> str:
    """長い文字起こしの中間を省いて、先頭と末尾を残す（SUM-10）。

    両端を残す理由:
        商談では、相手の課題は前半に、次にすることは後半に出やすい。
        先頭だけを切り出すと「次にすること」が落ち、
        末尾だけだと「何の話だったか」が落ちる。

    文字数で切る理由:
        正確にはモデルが読めるのはトークン数だが、トークン数を数えるには
        モデルごとの分割器が要る。日本語はおおよそ 1 文字 1 トークンなので、
        文字数で足切りすれば十分に安全側に倒せる。
    """
    if max_chars <= 0 or len(transcript) <= max_chars:
        return transcript
    # 先頭を多めに残す（会話の主題が出るのは前半のため）
    head_chars = max_chars * 2 // 3
    tail_chars = max_chars - head_chars
    return transcript[:head_chars] + ELLIPSIS + transcript[-tail_chars:]


def extract_bullets(text: str) -> str:
    """モデルの出力から箇条書きだけを取り出して整える（SUM-09）。

    なぜ要るか:
        小さいモデルは指示に完全には従わない。「以下が要約です」のような
        前置きを付けたり、6 行以上書いたり、「・」で始めたりする。
        そのまま保存すると、一覧の表示が揃わない。

    箇条書きが 1 行も無い場合:
        出力の先頭 5 行をそのまま使う。
        整えられないからといって空にすると、要約が無いのか
        整形に失敗したのかを後から区別できない。
    """
    bullets: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        for mark in _BULLET_MARKS:
            if line.startswith(mark):
                body = line[len(mark) :].strip()
                if body:
                    bullets.append(f"- {body}")
                break
        if len(bullets) >= MAX_BULLETS:
            break

    if bullets:
        return "\n".join(bullets)

    # 箇条書きが無いときの逃げ道。空行を落としてから先頭の数行を使う
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines[:MAX_BULLETS])


def summarize_transcript(transcript: str, *, settings: Settings | None = None) -> str:
    """文字起こしを要約して返す（箇条書き 3〜5 行）。

    返すもの:
        整えたあとの箇条書き。元の文字起こしは変更しない。

    stream=False にしている理由:
        Ollama は既定で生成を少しずつ返す（ストリーミング）。
        ここでは全部できてから保存するので、受け取るのを 1 回にする方が簡単。

    ログに本文を出さない理由:
        会話の中身（第三者の発言）なので、残す場所を増やさない。
        長さだけを出す（JOB-11 と同じ考え方）。
    """
    settings = settings or get_settings()
    trimmed = trim_transcript(transcript, settings.summary_max_input_chars)

    payload = {
        "model": settings.summary_model,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": _USER_PROMPT_TEMPLATE.format(transcript=trimmed)},
        ],
        "stream": False,
        "options": {
            "temperature": _TEMPERATURE,
            "num_predict": _NUM_PREDICT,
            "num_ctx": _NUM_CTX,
        },
    }

    url = f"{settings.ollama_url.rstrip('/')}/api/chat"
    logger.info(
        "要約を作ります: model=%s / 文字起こし %d 文字（モデルに渡すのは %d 文字）",
        settings.summary_model,
        len(transcript),
        len(trimmed),
    )
    try:
        response = httpx.post(url, json=payload, timeout=settings.summary_request_timeout_seconds)
    except httpx.HTTPError as exc:
        # 接続できない・時間切れ。Ollama が起動していないことが多い
        raise SummarizationError(
            f"Ollama に接続できません（{settings.ollama_url}）: {type(exc).__name__}"
        ) from exc

    if response.status_code != httpx.codes.OK:
        # 本文をそのまま載せない（プロンプト＝会話の中身が含まれうるため）。
        # Ollama はエラーを {"error": "..."} で返すので、その短い文言だけを取り出す
        detail = _error_message(response)
        raise SummarizationError(
            f"Ollama がエラーを返しました（HTTP {response.status_code}）: {detail}"
        )

    content = response.json().get("message", {}).get("content", "")
    if not isinstance(content, str) or not content.strip():
        raise SummarizationError("Ollama の応答に要約が含まれていません")

    summary = extract_bullets(content)
    logger.info("要約ができました: %d 文字 / %d 行", len(summary), len(summary.splitlines()))
    return summary


def _error_message(response: httpx.Response) -> str:
    """Ollama のエラー応答から、短い説明だけを取り出す。

    モデルが用意されていない場合の文言（"model ... not found" など）が入るので、
    そのままログと例外に載せると、何をすればよいかが分かる
    （`docker compose exec ollama ollama pull <モデル名>`）。
    """
    try:
        message = response.json().get("error", "")
    except ValueError:
        return "（応答を読み取れませんでした）"
    return str(message)[:200] if message else "（内容なし）"
