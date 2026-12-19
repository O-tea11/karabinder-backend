"""課題のベクトルをグループにまとめ、グループに名前を付ける（docs/specs/clusters.md）。

理由は docs/23-pain-point-clusters.md。

FastAPI にも DB にも依存させない:
    「このベクトルの列をグループに分ける」「この課題の列に名前を付ける」だけを行う。
    誰の課題を読み、結果をどこに保存するかは worker（app/workers/tasks/clusters.py）の仕事。

numpy を使う理由:
    まとめる計算は「全部の組の近さ」を何度も比べる。課題が 300 件なら組は約 4.5 万あり、
    Python の for 文で 1,024 次元の内積を取ると遅い。numpy なら行列の積 1 回で全部の組が出る。
    numpy は faster-whisper の依存としてすでに入っている（pyproject.toml に明示して書いた）。
"""

import logging
import re

import numpy as np

from app.core import ollama
from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)

# グループ名の長さの上限（文字。CLU-09）。一覧の 1 行に収まる長さ
MAX_CLUSTER_NAME_CHARS = 30


def cluster_by_average_linkage(
    vectors: list[list[float]], *, min_similarity: float
) -> list[list[int]]:
    """ベクトルを、平均連結の階層クラスタリングでグループに分ける（CLU-04）。

    戻り値:
        グループごとの添字の一覧。グループは大きい順、同じ大きさなら最初の添字の小さい順。
        グループの中の添字は小さい順。どのグループにも入らなかったものは 1 件だけのグループになる。

    やっていること:
        1. 最初は 1 件ずつが 1 つのグループ。
        2. いちばん近い 2 つのグループを 1 つにまとめる。
           グループ同士の近さは「片方の要素と、もう片方の要素の全部の組の近さの平均」。
        3. いちばん近い 2 つでも min_similarity に届かなくなったら止める。

    平均で比べる理由（単連結にしない）:
        「いちばん近い組」で比べると、A と B、B と C が近いだけで A・B・C が 1 つになり、
        両端の A と C はほとんど関係が無いのに同じグループに入る（鎖のようにつながる）。
        平均なら、グループの全員が互いにそれなりに近いときだけまとまる。

    k-means にしない理由:
        グループの数（k）を先に決める必要があり、どこにも入らない課題まで
        どれかのグループに押し込む。人ごとに課題の数も種類も違うので、k を決められない。

    計算量:
        まとめるたびに、グループ同士の近さの表（n × n）の 1 行を更新する。
        n 件なら最大 n 回なので、全体で n² × n の程度。1 人の課題は多くても数百件なので十分速い。
    """
    count = len(vectors)
    if count == 0:
        return []

    matrix = np.asarray(vectors, dtype=np.float64)
    # 長さを 1 にそろえる。そろえておけば内積がそのままコサイン類似度になる
    # （bge-m3 の出力はもともと長さ 1 だが、テストの値や別のモデルでも同じに扱えるように）
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    matrix = matrix / np.where(norms == 0, 1, norms)
    # グループ同士の近さの表。最初は要素同士の近さそのもの。
    # 自分自身（対角）と、まとめて消えたグループは -inf にして、最大値の候補から外す
    similarity = matrix @ matrix.T
    np.fill_diagonal(similarity, -np.inf)

    members: list[list[int]] = [[index] for index in range(count)]
    alive = [True] * count
    while True:
        # 最大値の位置。同じ値が複数あれば、表を左上から読んで最初のもの（結果を毎回同じにする）
        flat = int(np.argmax(similarity))
        keep, merged = divmod(flat, count)
        if similarity[keep, merged] < min_similarity:
            break
        if keep > merged:
            keep, merged = merged, keep
        # 平均連結の更新（Lance–Williams の式）。
        # 新しいグループと別のグループ X の近さは、元の 2 つと X の近さを、
        # 要素の数で重み付けした平均
        # （全部の組の近さの平均を、組を数え直さずに出せる）
        size_keep, size_merged = len(members[keep]), len(members[merged])
        updated = (size_keep * similarity[keep] + size_merged * similarity[merged]) / (
            size_keep + size_merged
        )
        similarity[keep, :] = updated
        similarity[:, keep] = updated
        similarity[keep, keep] = -np.inf
        similarity[merged, :] = -np.inf
        similarity[:, merged] = -np.inf
        members[keep] = sorted(members[keep] + members[merged])
        members[merged] = []
        alive[merged] = False

    groups = [members[index] for index in range(count) if alive[index]]
    return sorted(groups, key=lambda group: (-len(group), group[0]))


def central_order(vectors: list[list[float]]) -> list[int]:
    """グループの要素の添字を、ほかの要素との近さの平均が高い順（真ん中に近い順）に並べる。

    グループ名を作るとき、課題が多いグループでは真ん中に近いものから順にモデルへ渡す
    （端の課題は、グループの内容をあまり表していないことが多い）。
    同じ近さなら添字の小さい順（結果を毎回同じにする。CLU-07）。
    """
    matrix = np.asarray(vectors, dtype=np.float64)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    matrix = matrix / np.where(norms == 0, 1, norms)
    totals = (matrix @ matrix.T).sum(axis=1)
    # stable な並べ替えで、同じ値のときに元の順（添字の小さい順）を保つ
    return [int(index) for index in np.argsort(-totals, kind="stable")]


def medoid_index(vectors: list[list[float]]) -> int:
    """グループの中で、ほかの要素との近さの平均がいちばん高い要素の添字（CLU-10）。

    グループ名を作れなかったときに、その課題の文をそのまま名前にする。
    いちばん「真ん中」にある課題なら、グループの内容をいちばんよく表している。
    """
    return central_order(vectors)[0]


# モデルの出力の、名前の前に付きがちな飾り（CLU-09）
_LABEL = re.compile(r"^(?:グループ名|テーマ|名前)\s*[:：]\s*")
_BULLET = re.compile(r"^(?:[-*・•]\s*|[0-9０-９]+[.)．）]\s*)")
_QUOTES = "「」『』\"'“”‘’"

_SYSTEM_PROMPT = "あなたは商談の記録を整理するアシスタントです。日本語で簡潔に答えます。"

# 指示を短い箇条書きにする理由は要約・課題の抽出と同じ（小さいモデルは短い指示の方が従いやすい）
_USER_PROMPT_TEMPLATE = """次の課題は、似た困りごとを抱えた人たちから集めたものです。
共通するテーマを表す短い名前を 1 つだけ付けてください。

条件:
- 日本語の名詞句で、15 文字以内
- 名前だけを 1 行で出力する（説明や前置きは書かない）
- 課題に書かれていないことは足さない

課題:
{pain_points}"""

# 生成の設定。名前は 1 行なので、書く量は少なくてよい。読む量も課題が数十件ほど
_NUM_PREDICT = 40
_NUM_CTX = 2048


def parse_cluster_name(text: str) -> str | None:
    """モデルの出力から、グループ名だけを取り出す（CLU-09）。使えなければ None。

    小さいモデルは「テーマ: 〜」「「〜」」「- 〜。」のように飾りを付けたり、
    2 行目に説明を続けたりする。最初の空でない行だけを取り、飾りを外す。
    """
    for raw_line in text.splitlines():
        line = raw_line.strip().replace("**", "").replace("__", "")
        line = _BULLET.sub("", line)
        line = _LABEL.sub("", line)
        line = line.strip().strip(_QUOTES).strip().rstrip("。．.")
        if line:
            return line[:MAX_CLUSTER_NAME_CHARS] if _is_japanese_text(line) else None
        if raw_line.strip():
            # 飾りだけの行（「」など）。その次の行は説明であることが多いので、名前は無しとする
            return None
    return None


def _is_japanese_text(text: str) -> bool:
    """日本語の文字コード（CP932）で書ける文字だけでできているか（CLU-09）。

    qwen2.5 は中国語も学んだモデルで、日本語で答えさせても簡体字が混ざることがある
    （実機で「採用难」と出した。难 は「難」の簡体字）。簡体字の多くは CP932 に無いので、
    CP932 で書けない名前は使わず、真ん中の課題の文で代える（CLU-10）。

    日本語と同じ字形の簡体字（「学」など）は見分けられないが、それは日本語として読めるので困らない。
    """
    try:
        text.encode("cp932")
    except UnicodeEncodeError:
        return False
    return True


def name_cluster(pain_points: list[str], *, settings: Settings | None = None) -> str | None:
    """課題の一覧に共通するテーマの名前を、Ollama で作る（CLU-08）。使える名前が無ければ None。

    外部の API に送らない理由は要約と同じ（課題は会話の中身。CLU-01）。

    Ollama に繋がらない場合:
        ollama.OllamaError をそのまま外に出す。名前だけ課題の文で代えて保存すると、
        Ollama が止まっていることに気づけない（ジョブを失敗させて、前のグループを残す）。
    """
    settings = settings or get_settings()
    listing = "\n".join(f"- {text}" for text in pain_points)
    content = ollama.chat(
        _USER_PROMPT_TEMPLATE.format(pain_points=listing),
        settings,
        system=_SYSTEM_PROMPT,
        num_ctx=_NUM_CTX,
        num_predict=_NUM_PREDICT,
    )
    name = parse_cluster_name(content)
    # 名前の中身はログに出さない（課題の言い換えなので、会話の中身に当たる）
    logger.info(
        "グループ名を作りました: 課題 %d 件 / 名前 %s", len(pain_points), "あり" if name else "なし"
    )
    return name
