"""自分たちの機械で動かす LLM（Ollama）を HTTP で呼ぶ（docs/specs/summary.md §3）。

要約（app/core/summarize.py）と、タグ・業界の推定（app/core/classification.py）の
両方から使う。HTTP の組み立てとエラーの扱いを 1 か所にまとめるためのモジュール。
課題の抽出（app/core/pain_points.py）と、ベクトルへの変換（app/core/embeddings.py）も使う。

分けている理由:
    #26 の時点では要約だけだったので summarize.py の中に書いていたが、
    #29 で推定からも同じ呼び出しが要るようになった。
    2 か所に同じ try/except を書くと、捕まえる例外が増えたときに
    片方だけ直して食い違う（#25 で名刺画像と録音の route に
    同じ例外の組が複製されていたのと同じ形）。

外部の API に送らない:
    接続先は OLLAMA_URL（既定 http://localhost:11434）で、docker compose で
    同じ機械に立てたものを指す。会話の中身はサーバーの外に出ない（SUM-01）。
"""

import httpx

from app.core.config import Settings

# 生成の設定（SUM-07）。
#   temperature を低くする … 同じ入力から毎回だいたい同じ出力が出るようにする。
#                            要約も分類も創作ではないので、ばらつきは利点にならない
#   num_predict           … 出力の上限（トークン）。モデルが延々と書き続けるのを防ぐ
TEMPERATURE = 0.2
NUM_PREDICT = 400

# 呼び出し側が指定しなかったときの、モデルへの立場の説明。
# 短くしているのは、小さいモデルほど長い前置きで指示が薄まるため
DEFAULT_SYSTEM_PROMPT = "あなたは商談の記録を整理するアシスタントです。日本語で簡潔に答えます。"


class OllamaError(Exception):
    """Ollama を呼べなかった・応答が使えなかったことを表す（SUM-18、ATG-20）。

    例外にする理由:
        Ollama が起動していない・モデルが用意されていないといった状態は、
        直してから積み直せば成功する。ジョブを失敗（failed）にして
        気づけるようにするため、黙って空の結果を保存しない。
    """


def chat(
    prompt: str,
    settings: Settings,
    *,
    num_ctx: int,
    num_predict: int = NUM_PREDICT,
    system: str = DEFAULT_SYSTEM_PROMPT,
) -> str:
    """Ollama に 1 回問い合わせて、返ってきた文章を返す。

    stream=False にしている理由:
        Ollama は既定で生成を少しずつ返す（ストリーミング）。
        ここでは全部できてから使うので、受け取るのを 1 回にする方が簡単。

    num_ctx を呼び出し側から渡す理由:
        一度に読ませる量は用途で違う（要約は分割した 1 かたまり、
        推定は要約だけ）。CPU では広いほど遅くなるので、必要なだけにする。
    """
    payload = {
        "model": settings.summary_model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "options": {
            "temperature": TEMPERATURE,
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
        raise OllamaError("Ollama の応答が空でした")
    return content


def embed(
    texts: list[str], settings: Settings, *, timeout_seconds: float | None = None
) -> list[list[float]]:
    """Ollama で文章をベクトル（埋め込み）にする（docs/specs/embeddings.md EMB-01・EMB-02）。

    複数の文章を 1 回で渡す理由:
        要約と課題（最大 5 件）を 1 件ずつ問い合わせると、そのたびに
        HTTP の往復とモデルの準備が入る。/api/embed は配列を受け取れるので、
        会話記録 1 件ぶんを 1 回で済ませる（EMB-14）。

    返ってきた数を確かめる理由:
        呼ぶ側は「渡した順に返る」ことを前提に、要約と課題にベクトルを対応させる。
        数が足りないまま対応させると、課題に別の課題のベクトルが入ってしまう。

    chat と同じく、失敗はすべて OllamaError にする（呼ぶ側が httpx を知らずに済むように）。

    timeout_seconds を呼ぶ側から渡せる理由:
        ジョブ（ベクトルの作成）は長く待ってよいが、利用者が待っている検索（GET /search）は
        短く切り上げたい。省略すればジョブ向けの上限（summary_request_timeout_seconds）を使う。
    """
    payload = {"model": settings.embedding_model, "input": texts}
    url = f"{settings.ollama_url.rstrip('/')}/api/embed"
    timeout = (
        settings.summary_request_timeout_seconds if timeout_seconds is None else timeout_seconds
    )
    try:
        response = httpx.post(url, json=payload, timeout=timeout)
    except httpx.HTTPError as exc:
        raise OllamaError(
            f"Ollama に接続できません（{settings.ollama_url}）: {type(exc).__name__}"
        ) from exc

    if response.status_code != httpx.codes.OK:
        # 本文をそのまま載せない理由は chat と同じ（送った文章が含まれうる）
        detail = _error_message(response)
        raise OllamaError(f"Ollama がエラーを返しました（HTTP {response.status_code}）: {detail}")

    vectors = response.json().get("embeddings")
    if not isinstance(vectors, list) or len(vectors) != len(texts):
        count = len(vectors) if isinstance(vectors, list) else 0
        raise OllamaError(
            f"Ollama が返したベクトルの数が合いません（渡した {len(texts)} 件、返った {count} 件）"
        )
    return [[float(value) for value in vector] for vector in vectors]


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
