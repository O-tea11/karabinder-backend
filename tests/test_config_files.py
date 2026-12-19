"""設定ファイルのエンコーディングを検証するテスト。

なぜこのテストが必要なのか:
    Alembic は alembic.ini を configparser で読むが、その際
    encoding="locale" を指定している。つまり「実行環境のロケールの
    エンコーディング」で読まれる。

        Linux / CI        → UTF-8  （日本語のコメントも読める）
        日本語版 Windows  → cp932  （UTF-8 の日本語を読めず例外になる）

    実際に Phase 2 の時点で、alembic.ini に日本語のコメントを書いたため
    日本語版 Windows で全コマンドが次のエラーで失敗した。

        UnicodeDecodeError: 'cp932' codec can't decode byte 0x82 in position 628

    CI は Linux（UTF-8）で動くため、この不具合は CI では検出できない。
    ファイルの内容そのものを検査するテストにすることで、
    どの OS で実行しても同じ結果が出るようにしている。

同じ問題が起きないファイル:
    pyproject.toml  TOML の仕様で UTF-8 と決まっている
    .env            pydantic-settings に env_file_encoding="utf-8" を指定済み
    *.py            Python のソースは既定で UTF-8 として読まれる
    *.mako          Mako は既定で UTF-8 として読む
    *.yml           Docker Compose / GitHub Actions はいずれも UTF-8
"""

import ast
from pathlib import Path

# tests/ の 1 つ上がリポジトリのルート
REPO_ROOT = Path(__file__).resolve().parent.parent


def test_ini_files_are_ascii_only() -> None:
    """リポジトリ直下の .ini ファイルが ASCII のみで書かれていること。

    ASCII のみであれば、どのロケール（cp932 を含む）で読んでも同じ結果になる。
    """
    ini_files = sorted(REPO_ROOT.glob("*.ini"))

    # 検査対象が消えていたらテスト自体が無意味になるので、存在を確認する
    assert ini_files, "リポジトリ直下に .ini ファイルが見つかりません"

    for path in ini_files:
        content = path.read_bytes()
        try:
            content.decode("ascii")
        except UnicodeDecodeError as exc:
            offending = content[exc.start : exc.end]
            message = (
                f"{path.name} に ASCII 以外の文字が含まれています"
                f"（位置 {exc.start}, バイト列 {offending!r}）。\n"
                "Alembic は alembic.ini をロケールのエンコーディングで読むため、"
                "日本語版 Windows（cp932）では UnicodeDecodeError で失敗します。\n"
                "日本語の説明は alembic/env.py か docs/ に書いてください。"
            )
            raise AssertionError(message) from exc


def test_no_platform_dependent_strftime_codes() -> None:
    """app/ の中で %-m・%-d のような書式指定を使っていないこと。

    なぜこのテストが必要なのか:
        strftime のゼロ埋めなしの指定（パーセントとハイフンを続ける書き方）は
        glibc の拡張で、Windows の strftime には無い。使うと次の例外になる。

            ValueError: Invalid format string

        #34 でお礼メールの日付に使ってしまい、Linux の開発環境と CI では通るのに、
        Windows で API が 500 を返した。alembic.ini のエンコーディングと同じく、
        CI では検出できない種類の不具合なので、ファイルの内容を検査する。

    ast で文字列だけを見る理由:
        行の文字列として探すと、この書き方を説明したコメントや docstring まで
        引っかかる（最初の実装がそうなった）。
        構文木から文字列を取り出せば、コメントは対象に入らない。
        docstring も文字列なので、各定義の先頭の文字列は除く。

    直し方:
        f"{dt.year}年{dt.month}月{dt.day}日" のように組み立てる。
        ゼロ埋めでよければ %m・%d を使う（どの OS でも動く）。
    """
    offenders = []
    for path in sorted((REPO_ROOT / "app").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = _docstring_nodes(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if id(node) in docstrings or "%-" not in node.value:
                continue
            offenders.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}")

    assert not offenders, "Windows で動かない書式指定があります: " + ", ".join(offenders)


def _docstring_nodes(tree: ast.Module) -> set[int]:
    """モジュール・クラス・関数の docstring にあたる文字列の id を集める。"""
    found: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        first = node.body[0] if node.body else None
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            found.add(id(first.value))
    return found
