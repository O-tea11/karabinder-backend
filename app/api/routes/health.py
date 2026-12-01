"""疎通確認用のエンドポイント。

このファイルがやっていること:
    GET /health を定義し、サーバーが生きているかどうかを JSON で返す。

なぜ必要か:
    - 開発時に「サーバーは起動しているか」「設定は読めているか」を 1 回の
      リクエストで確認できる
    - 将来 Docker やホスティング環境に載せたとき、ヘルスチェックの宛先になる
      （応答しないコンテナを自動で再起動する仕組みが、この URL を叩く）
    - DB や外部サービスに依存しないため、アプリ本体だけを切り分けて確認できる
"""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.core.config import Settings, get_settings
from app.schemas.health import HealthResponse

# APIRouter はエンドポイントをファイルごとに分けて定義するための仕組み。
# ここで作ったルーターを routes/__init__.py が束ね、main.py が登録する。
# tags は /docs 上でエンドポイントをグループ化する見出しになる。
router = APIRouter(tags=["health"])

# 依存性注入の型エイリアス。
# Annotated[型, Depends(関数)] と書くと、FastAPI は「この引数は
# get_settings() の戻り値を入れてほしい」と解釈する。
# エイリアスにしておけば、複数のエンドポイントで同じ 1 行を書き回さずに済む。
SettingsDep = Annotated[Settings, Depends(get_settings)]


@router.get("/health")
def health_check(settings: SettingsDep) -> HealthResponse:
    """サーバーの状態と、読み込まれている設定を返す。

    戻り値の型ヒント（-> HealthResponse）を書くだけで、FastAPI が
    レスポンスの整形と OpenAPI への登録を行う。response_model= を
    別途指定する必要はない。
    """
    return HealthResponse(
        status="ok",
        app_name=settings.app_name,
        environment=settings.environment,
    )
