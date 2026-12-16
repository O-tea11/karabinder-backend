"""Ollama（自分たちの機械で動かす LLM）に 1 回問い合わせる。

要約（app/core/summarize.py）と課題の抽出（app/core/pain_points.py）の両方が使う。

切り出している理由:
    どちらも「指示を渡して、返ってきた文章を受け取る」だけで、
    違うのは指示の文言と生成の設定だけ。接続できないときや
    モデルが無いときの扱い（ジョブを失敗させる。SUM-18・PAIN-18）も同じなので、
    1 か所にまとめておけば、扱いが機能ごとにずれない。

テキストを外部の API に送らない（SUM-01・PAIN-01）:
    接続先は settings.ollama_url だけ。ここに外部の事業者のホストを設定しない（SUM-04）。
"""

import httpx

from app.core.config import Settings


class OllamaError(Exception):
    """Ollama から答えを受け取れなかったことを表す。

    httpx の例外をそのまま外に出さない理由:
        呼ぶ側（ジョブ）が httpx を知らなくて済むようにする。
        「Ollama が起動していない」「モデルが無い」は、直してから積み直せば
        成功するので、ジョブを失敗（failed）にして気づけるようにする。
    """


def chat(
    prompt: str,
    settings: Settings,
    *,
    system: str,
    num_ctx: int,
    num_predict: int,
    temperature: float,
) -> str:
    """Ollama に 1 回問い合わせて、返ってきた文章を返す。

    stream=False にしている理由:
        Ollama は既定で生成を少しずつ返す（ストリーミング）。
        ここでは全部できてから使うので、受け取るのを 1 回にする方が簡単。

    生成の設定を引数にしている理由:
        要約は長い文章を読んで 5 行を書き、課題の抽出は 5 行を読んで数行を書く。
        読む量（num_ctx）と書く量（num_predict）が機能ごとに違い、
        CPU ではどちらも広げるほど遅くなるので、呼ぶ側が必要なだけを渡す。
    """
    payload = {
        "model": settings.summary_model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "options": {
            "temperature": temperature,
            "num_predict": num_predict,
            "num_ctx": num_ctx,
        },
    }
    url = f"{settings.ollama_url.rstrip('/')}/api/chat"
    try:
        response = httpx.post(url, json=payload, timeout=settings.summary_request_timeout_seconds)
    except httpx.HTTPError as exc:
        # 接続できない・時間切れ。Ollama が起動していないことが多い
        raise OllamaError(
            f"Ollama に接続できません（{settings.ollama_url}）: {type(exc).__name__}"
        ) from exc

    if response.status_code != httpx.codes.OK:
        # 本文をそのまま載せない（プロンプト＝会話の中身が含まれうるため）。
        # Ollama はエラーを {"error": "..."} で返すので、その短い文言だけを取り出す
        detail = _error_message(response)
        raise OllamaError(f"Ollama がエラーを返しました（HTTP {response.status_code}）: {detail}")

    content = response.json().get("message", {}).get("content", "")
    if not isinstance(content, str) or not content.strip():
        raise OllamaError("Ollama の応答に本文が含まれていません")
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
