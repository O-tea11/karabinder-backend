"""全モデルの親クラス（Base）と、制約の命名規則を定義する。

このファイルがやっていること:
    SQLAlchemy の DeclarativeBase を継承した Base を作る。
    models/ の各クラスはこの Base を継承し、Base はそれらの情報を
    metadata という 1 つの入れ物に集める。

なぜ Base を独立したファイルにするのか:
    models/card.py と models/conversation.py の両方が Base を必要とする。
    もし card.py の中に Base を定義すると、conversation.py が card.py を
    import することになり、テーブルが増えるほど依存が絡まる。
    Base だけを独立させれば、各モデルは Base のみに依存する。
"""

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

# 制約・インデックスの名前を自動で決めるためのルール。
#
# なぜ必要か:
#   インデックスや制約に名前を付けずにテーブルを作ると、DB が勝手に
#   名前を決める（PostgreSQL なら cards_company_key など）。
#   その状態でマイグレーションの「巻き戻し（downgrade）」を書くと、
#   「どの名前の制約を消すのか」が環境によって変わり、失敗する。
#   命名規則を固定しておくと、Alembic が常に同じ名前を生成するため
#   upgrade と downgrade が対称になる。
#
# 記号の意味:
#   %(table_name)s     → テーブル名        %(column_0_name)s → 最初の列名
#   %(constraint_name)s → 制約名            %(referred_table_name)s → 参照先テーブル名
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",  # インデックス
    "uq": "uq_%(table_name)s_%(column_0_name)s",  # ユニーク制約
    "ck": "ck_%(table_name)s_%(constraint_name)s",  # チェック制約
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",  # 外部キー
    "pk": "pk_%(table_name)s",  # 主キー
}


class Base(DeclarativeBase):
    """SQLAlchemy のモデルの基底クラス。

    SQLAlchemy 2.0 からは、1.x の declarative_base() 関数ではなく
    DeclarativeBase を継承する書き方が推奨されている。
    クラスなので型チェッカ（mypy）がモデルの型を正しく追跡できる。

    metadata はこの Base を継承した全テーブルの定義が集まる場所で、
    Alembic はここを見て「コードの定義」と「DB の実際の状態」の差分を取る。
    """

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
