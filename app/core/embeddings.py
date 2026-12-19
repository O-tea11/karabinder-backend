"""要約と課題を、意味の近さを測れるベクトルにする（docs/specs/embeddings.md）。

理由は docs/22-embeddings.md。

FastAPI にも DB にも依存させない:
    「この文章の列をベクトルの列にする」だけを行う。何を変換に回し、
    どこに保存するかは worker（app/workers/tasks/embeddings.py）の仕事。
    列の型（app/models/）はこのモジュールの EMBEDDING_DIMENSIONS を参照する
    （課題の文字数の上限 MAX_PAIN_POINT_CHARS と同じ向き）。
"""

import logging

from app.core import ollama
from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)

# ベクトルの次元数（EMB-03）。bge-m3 の出力の大きさ。
#
# 1 か所に置く理由:
#   DB の列の型（vector(1024)）と、ジョブが保存の前に行う確認（EMB-04）の両方が使う。
#   別々に書くと、片方だけ直して食い違ったときに、保存で初めて気づくことになる
EMBEDDING_DIMENSIONS = 1024


def has_summary_text(summary: str | None) -> bool:
    """要約として変換に回せる中身があるか（EMB-06）。

    空白だけの要約を変換しない理由:
        中身の無い文章のベクトルは、どの検索語にもそれなりに近くなりうる。
        検索で意味のない会話記録が上に出てこないよう、「要約が無い」と同じに扱う。
    """
    return summary is not None and bool(summary.strip())


def embed_texts(
    texts: list[str],
    *,
    settings: Settings | None = None,
    timeout_seconds: float | None = None,
) -> list[list[float]]:
    """文章の列を、同じ順番のベクトルの列にする。

    次元数を確かめる理由（EMB-04）:
        EMBEDDING_MODEL を次元数の違うモデルに変えると、列（vector(1024)）に入らない。
        保存の時点で DB のエラーになるより先に、何が起きたか分かる形で止める。
        次元数が偶然同じ別のモデルは見分けられないので、モデルを変えるときは
        マイグレーションで列を作り直し、全部作り直す（仕様 §1.2）。

    ログに文章を出さない理由:
        要約も課題も会話の中身（第三者の発言）なので、残す場所を増やさない（EMB-18）。
    """
    settings = settings or get_settings()
    logger.info("ベクトルにします: model=%s / %d 件", settings.embedding_model, len(texts))
    vectors = ollama.embed(texts, settings, timeout_seconds=timeout_seconds)
    for vector in vectors:
        if len(vector) != EMBEDDING_DIMENSIONS:
            raise ollama.OllamaError(
                f"ベクトルの次元数が {len(vector)} でした（{EMBEDDING_DIMENSIONS} を想定）。"
                f"EMBEDDING_MODEL（{settings.embedding_model}）を確かめてください"
            )
    return vectors
