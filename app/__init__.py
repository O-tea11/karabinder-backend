"""アプリケーション本体のパッケージ。

ここから下が FastAPI アプリの実装で、リポジトリ直下の設定ファイル
(pyproject.toml / docker-compose.yml / alembic.ini) とは分離している。

パッケージとして切っておくことで、どこから実行しても
`from app.core.config import settings` のような絶対インポートで書ける。
相対インポートに頼ると、API サーバーから実行したときとワーカーから
実行したときでインポートが解決できず壊れることがある。
"""
