"""課題のベクトルのまとめ方と、グループ名の整え方のテスト（docs/specs/clusters.md）。

DB も Ollama も要らない部分（純粋な計算と文字列の整形）だけをここで確かめる。

向きの作り方:
    2 次元の角度で作る（残りの成分は 0）。角度 θ₁ と θ₂ のベクトルのコサイン類似度は
    cos(θ₁ - θ₂) なので、「どれとどれがどれだけ近いか」をテストの側で決められる。
"""

import math

import pytest

from app.core.clustering import cluster_by_average_linkage, medoid_index, parse_cluster_name
from app.core.embeddings import EMBEDDING_DIMENSIONS


def _at(degrees: float) -> list[float]:
    vector = [0.0] * EMBEDDING_DIMENSIONS
    vector[0] = math.cos(math.radians(degrees))
    vector[1] = math.sin(math.radians(degrees))
    return vector


# cos(20°) ≈ 0.94、cos(90°) = 0。しきい値 0.7 なら、20° 以内はまとまり、90° 離れたものは別
def test_groups_close_vectors_and_separates_far_ones() -> None:
    vectors = [_at(0), _at(90), _at(10), _at(100), _at(200)]

    assert cluster_by_average_linkage(vectors, min_similarity=0.7) == [[0, 2], [1, 3], [4]]


def test_uses_average_linkage_not_single_linkage() -> None:
    """鎖のようにつながっただけのものを 1 つにまとめないこと（平均で比べる理由）。

    a と b、b と c はそれぞれ 0.8 で近いが、a と c は 0.28 しかない。
    「いちばん近い 2 つ」で比べる（単連結）と a・b・c が 1 つになり、
    両端の a と c はほとんど関係が無いのに同じグループに入る。
    平均で比べると、{a, b} と c の近さは (0.28 + 0.8) / 2 = 0.54 で、0.7 に届かない。
    """
    angle = math.degrees(math.acos(0.8))
    vectors = [_at(0), _at(angle), _at(2 * angle)]

    assert cluster_by_average_linkage(vectors, min_similarity=0.7) == [[0, 1], [2]]


def test_ties_are_broken_the_same_way_every_time() -> None:
    """同じ近さの組が複数あるときも、毎回同じ組からまとめること（CLU-07、T-02）。

    0°・30°・60° では、0°–30° と 30°–60° がどちらも cos30° ≈ 0.87 で並ぶ。
    表を左上から読んで最初の組（0°–30°）をまとめ、{0°, 30°} と 60° の近さは
    (0.5 + 0.87) / 2 ≈ 0.68 で 0.7 に届かないので、60° は 1 件のまま残る。
    """
    vectors = [_at(0), _at(30), _at(60)]

    results = {
        tuple(map(tuple, cluster_by_average_linkage(vectors, min_similarity=0.7))) for _ in range(5)
    }

    assert results == {((0, 1), (2,))}


def test_everything_alone_when_threshold_is_high() -> None:
    vectors = [_at(0), _at(10), _at(20)]

    assert cluster_by_average_linkage(vectors, min_similarity=0.999) == [[0], [1], [2]]


def test_empty_and_single() -> None:
    assert cluster_by_average_linkage([], min_similarity=0.7) == []
    assert cluster_by_average_linkage([_at(0)], min_similarity=0.7) == [[0]]


def test_groups_are_ordered_by_size_then_first_member() -> None:
    """大きいグループから順に、同じ大きさなら先に出てくる要素の順に返すこと。

    順番を決め切っておかないと、同じデータでも作り直すたびにグループの順が入れ替わる。
    """
    vectors = [_at(90), _at(0), _at(5), _at(10), _at(95)]

    assert cluster_by_average_linkage(vectors, min_similarity=0.7) == [[1, 2, 3], [0, 4]]


def test_medoid_is_the_most_central_member() -> None:
    """グループの中で、ほかの要素との近さの平均がいちばん高い要素を選ぶこと。"""
    vectors = [_at(0), _at(10), _at(20)]

    assert medoid_index(vectors) == 1


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("在庫管理の手間", "在庫管理の手間"),
        ("「在庫管理の手間」", "在庫管理の手間"),
        ("- 在庫管理の手間。", "在庫管理の手間"),
        ("テーマ: 在庫管理の手間", "在庫管理の手間"),
        ("**在庫管理の手間**\n説明: 在庫の数え方に困っている", "在庫管理の手間"),
        ('"在庫管理の手間"', "在庫管理の手間"),
        ("", None),
        ("   \n", None),
        ("「」", None),
        # 日本語の文字コードで書けない文字（中国語の簡体字）を含む名前は使わない。
        # 実機で qwen2.5 が「採用难」（难 は「難」の簡体字）と出した（CLU-19）
        ("採用难", None),
        ("IT 化の遅れ", "IT 化の遅れ"),
    ],
)
def test_parse_cluster_name(output: str, expected: str | None) -> None:
    """モデルの出力から、グループ名だけを取り出すこと。使えなければ None。"""
    assert parse_cluster_name(output) == expected


def test_parse_cluster_name_cuts_long_names() -> None:
    assert parse_cluster_name("あ" * 50) == "あ" * 30
