"""アプリ全体の設定値を環境変数から読み込む。

このファイルがやっていること:
    環境変数（および .env ファイル）を読み、型を検証して Settings オブジェクトにする。

なぜ os.environ を直接使わないのか:
    os.environ["APP_NAME"] は常に str を返すため、数値や真偽値は自分で変換する
    必要があり、設定ミスは「実行中に初めて」判明する。
    pydantic-settings を使うと、起動した時点で型を検証して落ちるので、
    設定ミスを本番稼働中ではなくデプロイ時に発見できる。
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """環境変数から読み込む設定値。

    BaseSettings を継承すると、各フィールドの値が次の優先順で探される。

        1. 環境変数（例: APP_NAME=...）
        2. .env ファイルの記述
        3. ここに書いたデフォルト値

    フィールド名は小文字だが、環境変数は大文字で書いてよい（大文字小文字を区別しない）。
    """

    model_config = SettingsConfigDict(
        # 読み込む .env ファイル。存在しなくてもエラーにはならない
        env_file=".env",
        env_file_encoding="utf-8",
        # .env に Settings で定義していないキーが書かれていても無視する。
        # "forbid" にすると未知のキーでエラーになるが、ワーカー用の設定などを
        # 同じ .env に同居させたいため ignore にしている
        extra="ignore",
    )

    app_name: str = "Karabinder API"

    # Literal にすると、この 3 つ以外の値を書いたときに起動時点で落ちる。
    # str にしてしまうと "prodcution" のような打ち間違いに気づけない
    environment: Literal["local", "staging", "production"] = "local"

    # CORS で許可するオリジン。
    # default_factory を使う理由: リストのような変更可能なオブジェクトを
    # デフォルト値に直接書くと、全インスタンスで同じリストを共有してしまう
    # （Python の「可変デフォルト引数」と同じ問題）。呼ばれるたびに
    # 新しいリストを作る関数を渡すことで、これを避ける。
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:8081", "http://localhost:19006"],
    )

    # PostgreSQL への接続先。
    #
    # URL の読み方:
    #   postgresql+psycopg://karabinder:karabinder@localhost:5432/karabinder
    #   ─────────┬──────── ─────┬──── ─────┬──── ────┬──── ─┬── ────┬─────
    #            方言+ドライバ   ユーザー   パスワード  ホスト  ポート  DB 名
    #
    # なぜ psycopg（3 系）を使うのか:
    #   PostgreSQL に接続するドライバには psycopg2 と psycopg（3 系）がある。
    #   psycopg2 は長く使われてきたが開発が落ち着いており、psycopg 3 は
    #   非同期（async）に対応し、サーバー側プリペアドステートメントなどの
    #   新しい機能を持つ。将来 async に移行する可能性を残すため 3 系を選んだ。
    #   SQLAlchemy 2.0 も psycopg 3 を正式にサポートしている。
    #
    # デフォルト値を書いている理由:
    #   docker-compose.yml の設定と一致させてあるので、.env が無くても
    #   ローカルでは動く。本番では必ず環境変数 DATABASE_URL で上書きする
    #   （パスワードをリポジトリに置かないため）。
    database_url: str = "postgresql+psycopg://karabinder:karabinder@localhost:5432/karabinder"


@lru_cache
def get_settings() -> Settings:
    """設定を読み込んで返す（2 回目以降はキャッシュを返す）。

    なぜ関数にするのか:
        モジュールの読み込み時に settings = Settings() としてしまうと、
        import した瞬間に .env を読もうとするため、テストで設定を差し替えられない。
        関数にしておけば、FastAPI の Depends(get_settings) 経由で注入でき、
        テスト時は app.dependency_overrides で別の Settings に差し替えられる。

    なぜ @lru_cache を付けるのか:
        .env の読み込みとファイル I/O をリクエストごとに繰り返さないため。
        引数のない関数に付けると、実質シングルトンとして振る舞う。
    """
    return Settings()
