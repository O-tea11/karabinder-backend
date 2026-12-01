"""Alembic がマイグレーションを実行するときの設定。

このファイルがやっていること:
    1. どの DB に接続するかを決める（アプリと同じ app.core.config から取る）
    2. 「コードにあるべきテーブルの定義」として Base.metadata を渡す
    3. マイグレーションを実行する

Alembic の仕組み:
    Alembic は「コードのモデル定義」と「DB の実際の状態」を比較して、
    差分を埋める SQL を書いたファイル（マイグレーション）を生成する。
    DB 側には alembic_version というテーブルが作られ、
    「どのマイグレーションまで適用したか」が記録される。

    alembic revision --autogenerate -m "説明"   差分からファイルを生成
    alembic upgrade head                        未適用のものを順に適用
    alembic downgrade -1                        1 つ前に戻す
    alembic current                             今どこまで適用済みか
    alembic history                             履歴の一覧
    alembic check                               モデルと DB が一致しているか

注意: alembic.ini には日本語を書かないこと
    Alembic は alembic.ini を encoding="locale" で読む。日本語版 Windows では
    ロケールのエンコーディングが cp932 になるため、UTF-8 で保存された日本語の
    コメントを読もうとして UnicodeDecodeError で全コマンドが失敗する。

        UnicodeDecodeError: 'cp932' codec can't decode byte 0x82 ...

    このファイル（Python のソース）と docs/ の Markdown は UTF-8 として
    読まれるため日本語を書いてよい。設定の説明が必要な場合はここに書く。
    tests/test_config_files.py が alembic.ini の ASCII 以外の文字を検出する。
"""

from logging.config import fileConfig

from sqlalchemy import create_engine, pool

from alembic import context
from app.core.config import get_settings

# app.models を import することが重要。
# モデルのクラスは import された時点で Base.metadata に登録される。
# import し忘れると Alembic からそのテーブルが見えず、
# 「テーブルを削除する」という誤ったマイグレーションが生成される。
from app.models import Base

# alembic.ini の内容を読み込んだオブジェクト
config = context.config

# alembic.ini に書かれたログ設定を適用する（実行した SQL の表示などに使う）
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 接続先は alembic.ini の sqlalchemy.url ではなく、アプリと同じ設定から取る。
#
# なぜそうするのか:
#   alembic.ini に接続文字列を書くと、パスワードがリポジトリに入ってしまう。
#   また、アプリと Alembic で接続先が違うという事故（アプリは本番 DB、
#   マイグレーションはローカル DB など）も起きうる。
#   .env を単一の情報源にすることで、両者が必ず同じ DB を指す。
settings = get_settings()

# 「コードではこうなっているべき」という定義の集まり。
# autogenerate はこれと DB の実際の状態を比較する。
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """DB に接続せず、実行される SQL をテキストとして出力するモード。

    `alembic upgrade head --sql` のように使う。
    本番の DB を直接触れない場合に、DBA へ渡す SQL を書き出す用途。
    """
    context.configure(
        url=settings.database_url,
        target_metadata=target_metadata,
        # パラメータを埋め込んだ、そのまま実行できる SQL を出力する
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """実際に DB へ接続してマイグレーションを適用するモード（通常こちら）。"""
    # poolclass=pool.NullPool は「接続をプールせず、使ったら閉じる」指定。
    # マイグレーションは 1 回実行して終わるコマンドなので、
    # 接続を使い回す必要がなく、終了時に接続が残らない方が安全。
    connectable = create_engine(settings.database_url, poolclass=pool.NullPool)

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            # 列の型変更を検出する。既定では無効で、
            # String(255) → String(500) のような変更が見逃される
            compare_type=True,
            # サーバー側の既定値（server_default）の変更も検出する
            compare_server_default=True,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
