"""文字起こしを要約する（Ollama で動かすローカル LLM）。

仕様は docs/specs/summary.md、理由は docs/18-summary.md。

テキストを外部の API に送らない:
    文字起こしには会話の相手（第三者）が話した内容がそのまま入る。
    クラウドの LLM に送ると、個人情報の第三者提供（外国にある第三者への提供を含む）
    の検討が必要になる。自分たちの機械で動かす LLM なら、その検討が要らない（SUM-01）。

Ollama を HTTP で呼ぶ理由:
    文字起こし（faster-whisper）はライブラリとして Python のプロセスに読み込むが、
    LLM は別のプロセス（Ollama）に任せて HTTP で呼ぶ。
    モデルの取得・更新・メモリの管理を Ollama に任せられ、
    worker のプロセスに数 GB のモデルを抱えずに済む（docs/18-summary.md §3）。

FastAPI にも DB にも依存させない:
    「このテキストを要約する」だけを行う。呼ぶのは worker
    （app/workers/tasks/summarize.py）で、文字起こしの取得と保存はそちらの仕事。
"""

import logging
import math
import re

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
# 1 回に渡すのは 1 かたまり（_CHUNK_CHARS）なので、広い num_ctx は要らない。
# CPU ではここを広げるほど遅くなるため、必要なだけにする
_NUM_CTX_PART = 4096
# まとめのときは、部分ごとの要点を全部渡すので少し広く取る
_NUM_CTX_COMBINE = 8192

# 分割して要約するときの 1 かたまりの大きさの上限（文字）。
# 実際には、この値を超えない範囲で等分する（3,442 文字なら 1,721 文字ずつ）。
#
# 2500 にしている理由:
#   小さいモデルは、長い文章を渡すと冒頭だけを読んで薄くまとめる
#   （実機で 3,400 文字ほどを一度に渡したところ、冒頭の数行ぶんしか要約されなかった）。
#   1 回に渡す量を減らせば、その範囲はきちんと読む。
#   小さくするほど回数が増えて遅くなるので、その折り合いの値。
_CHUNK_CHARS = 2500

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

# 分割したときに、かたまりごとに使う指示（SUM-10）。
# 「この部分のことだけ書く」と明示しないと、モデルは毎回
# 会話全体をまとめようとして、結局どの部分も薄くなる
_PART_PROMPT_TEMPLATE = """次の文章は、1 つの会話の文字起こしを分割したうちの一部です。
この部分に出てくる要点だけを、日本語の箇条書きで書き出してください。

条件:
- 各行は「- 」で始める
- この部分に書かれていないことは書かない（推測で補わない）
- 会話全体のまとめは書かない（この部分のことだけ）
- 前置きや説明は書かず、箇条書きだけを出力する

文字起こし（{index}/{total}）:
{chunk}"""

# 部分ごとの要点をまとめて、最終的な要約にするときの指示（SUM-10）
_COMBINE_PROMPT_TEMPLATE = """次は、1 つの会話の文字起こしを分割して、部分ごとに書き出した要点です。
これらをまとめて、会話全体の要約を作ってください。

条件:
- 日本語の箇条書きで、3 行以上 5 行以内
- 各行は「- 」で始める
- **どの部分の要点も必ず 1 つ以上反映する**（前半だけにしない）
- 会話の終わりの方に出てくる「次にすること」を必ず入れる
- 相手の課題、検討の状況、次にすることを中心に書く
- 下の要点に無いことは書かない（推測で補わない）
- 同じ内容が重なっている場合は 1 行にまとめる
- 前置きや説明は書かず、箇条書きだけを出力する

部分ごとの要点:
{parts}"""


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


def split_into_chunks(text: str, chunk_chars: int) -> list[str]:
    """文字起こしを、だいたい等しい大きさのかたまりに分ける（SUM-10）。

    chunk_chars は「1 かたまりの上限」で、実際にはそれ以下の等分になる。

    等分にする理由（実機で分かった）:
        先頭から chunk_chars ずつ詰めていくと、最後のかたまりだけが
        極端に小さくなる（3,442 文字なら 2,500 + 942）。
        小さいかたまりから出てくる要点は分量も少なく、
        まとめの段で前半の要点に埋もれて落ちた。
        同じ数に分けるなら等分した方が、どの部分も同じ重みで扱われる。

    文（「。」か改行）の区切りで分ける理由:
        文字数だけで機械的に切ると、文の途中で切れて意味が変わる。
        「見積もりは出せません」が「見積もりは出せ」と「ません」に
        分かれると、要約が逆の意味になりかねない。

    1 文が長すぎる場合:
        句点が無いまま上限を超えることがある（話し言葉の
        文字起こしでは珍しくない）。その場合だけは文字数で切る。
    """
    if chunk_chars <= 0 or len(text) <= chunk_chars:
        return [text]

    # 何個に分けるかを先に決め、その数で等分した大きさを目安にする。
    # 例: 3,442 文字・上限 2,500 → 2 個に分け、1 個あたり約 1,721 文字
    count = math.ceil(len(text) / chunk_chars)
    target = math.ceil(len(text) / count)

    # 目安が上限ぎりぎりになる場合は、1 個増やして割り直す。
    #
    # なぜ必要か:
    #   目安が上限に近いと、「目安に達したら閉じる」より先に
    #   上限での足切りが起きて、下の工夫が効かなくなる
    #   （例: 4,933 文字なら 2 個・目安 2,467 で、2,421 + 2,389 + 123 になる）。
    #   1 個増やせば目安が十分小さくなり、等分に収まる（3 個・1,645 文字ずつ）。
    #   生成の回数は 1 回増えるが、偏って情報が落ちるよりはよい。
    if target > chunk_chars * 0.95:
        count += 1
        target = math.ceil(len(text) / count)

    # 「目安を超えない」ではなく「目安に達したら閉じる」にしている理由
    # （セルフレビューで見つけた）:
    #   文の区切りで詰めるので、目安ちょうどには収まらない。
    #   超えないように詰めると各かたまりが目安より少し小さくなり、
    #   その端数が積もって、最後に極端に小さいかたまりができる
    #   （例: 5,000 文字が 2,481 + 2,406 + 113）。
    #   これは、この関数が直そうとしている偏りそのもの。
    #
    #   目安に達した時点で閉じれば、各かたまりは目安ちょうどか少し上になり、
    #   決めた個数に収まる。はみ出すのは 1 文ぶんなので、
    #   上限（chunk_chars）だけは別に守る。
    chunks: list[str] = []
    current = ""
    for sentence in _split_sentences(text):
        for piece in _split_long_sentence(sentence, target):
            # 上限は必ず守る（モデルに一度に渡す量を抑えるための値のため）
            if current and len(current) + len(piece) > chunk_chars:
                chunks.append(current)
                current = ""
            current += piece
            # 最後のかたまりには残り全部を入れるので、ここでは閉じない
            if len(current) >= target and len(chunks) < count - 1:
                chunks.append(current)
                current = ""
    if current:
        chunks.append(current)
    return chunks


def _split_sentences(text: str) -> list[str]:
    """文の区切り（「。」と改行）を残したまま分ける。"""
    return [part for part in re.findall(r"[^。\n]*[。\n]|[^。\n]+", text) if part]


def _split_long_sentence(sentence: str, chunk_chars: int) -> list[str]:
    """句点が無いまま長くなった文を、文字数で切り分ける。"""
    if len(sentence) <= chunk_chars:
        return [sentence]
    return [sentence[i : i + chunk_chars] for i in range(0, len(sentence), chunk_chars)]


def summarize_transcript(transcript: str, *, settings: Settings | None = None) -> str:
    """文字起こしを要約して返す（箇条書き 3〜5 行）。

    分割して要約してからまとめる（map-reduce）理由（SUM-10）:
        長い文字起こしを一度に渡すと、小さいモデルは冒頭だけを読んで
        薄くまとめる。実機で 3,400 文字ほどを一度に渡したところ、
        冒頭の数行ぶんしか要約されなかった。
        かたまりごとに要点を書き出させてから、それらをまとめると、
        会話全体が要約に入る。

        代わりに、生成の回数が「かたまりの数 + 1」になる。
        CPU では回数がそのまま時間になるので、かたまりを小さくしすぎない。

    かたまりが 1 つで済む場合:
        短い会話では分割せず、1 回で要約する（余計な往復を増やさない）。

    返すもの:
        整えたあとの箇条書き。元の文字起こしは変更しない。

    ログに本文を出さない理由:
        会話の中身（第三者の発言）なので、残す場所を増やさない。
        長さと件数だけを出す（JOB-11 と同じ考え方）。
    """
    settings = settings or get_settings()
    trimmed = trim_transcript(transcript, settings.summary_max_input_chars)
    chunks = split_into_chunks(trimmed, _CHUNK_CHARS)

    logger.info(
        "要約を作ります: model=%s / 文字起こし %d 文字（モデルに渡すのは %d 文字を %d 個に分割）",
        settings.summary_model,
        len(transcript),
        len(trimmed),
        len(chunks),
    )

    if len(chunks) == 1:
        content = _chat(
            _USER_PROMPT_TEMPLATE.format(transcript=chunks[0]), settings, num_ctx=_NUM_CTX_PART
        )
    else:
        parts: list[str] = []
        for index, chunk in enumerate(chunks, start=1):
            logger.info("部分 %d/%d を要約しています（%d 文字）", index, len(chunks), len(chunk))
            part = _chat(
                _PART_PROMPT_TEMPLATE.format(index=index, total=len(chunks), chunk=chunk),
                settings,
                num_ctx=_NUM_CTX_PART,
            )
            # 部分ごとの出力も箇条書きに整えてからまとめに渡す。
            # 前置きが混ざったままだと、まとめの段で前置きまで要約されてしまう。
            #
            # 「◯/◯ の要点」という見出しを付ける理由:
            #   見出しが無いと、まとめの段でどこまでが 1 つの部分か分からず、
            #   前半の要点だけを採用して後半を落とすことがあった（実機で確認）
            parts.append(f"【{index}/{len(chunks)} の要点】\n{_clean_part(part)}")
        logger.info("部分の要点をまとめています（%d 個）", len(parts))
        content = _chat(
            _COMBINE_PROMPT_TEMPLATE.format(parts="\n".join(parts)),
            settings,
            num_ctx=_NUM_CTX_COMBINE,
        )

    summary = extract_bullets(content)
    logger.info("要約ができました: %d 文字 / %d 行", len(summary), len(summary.splitlines()))
    return summary


def _clean_part(text: str) -> str:
    """部分ごとの出力から、箇条書きの行だけを残す。

    extract_bullets と違って行数を絞らない理由:
        ここはまとめに渡す材料なので、5 行に切ると
        後半の部分の情報が落ちる。前置きを捨てるだけにする。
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
    if bullets:
        return "\n".join(bullets)
    # 箇条書きが無いときは、空行を落としてそのまま渡す（材料を失わない）
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def _chat(prompt: str, settings: Settings, *, num_ctx: int) -> str:
    """Ollama に 1 回問い合わせて、返ってきた文章を返す。

    stream=False にしている理由:
        Ollama は既定で生成を少しずつ返す（ストリーミング）。
        ここでは全部できてから使うので、受け取るのを 1 回にする方が簡単。
    """
    payload = {
        "model": settings.summary_model,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "options": {
            "temperature": _TEMPERATURE,
            "num_predict": _NUM_PREDICT,
            "num_ctx": num_ctx,
        },
    }
    url = f"{settings.ollama_url.rstrip('/')}/api/chat"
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
    return content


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
