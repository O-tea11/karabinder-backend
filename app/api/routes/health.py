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

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings, get_settings
from app.db.session import DbSession
from app.schemas.health import DatabaseHealthResponse, HealthResponse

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


@router.get(
    "/health/db",
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "DB に接続できない、またはマイグレーションが未適用",
        },
    },
)
def health_check_db(db: DbSession) -> DatabaseHealthResponse:
    """DB に接続できるかと、適用済みのマイグレーションを返す。

    /health と分けている理由:
        /health はホスティング環境のヘルスチェック先として使うため、
        DB の状態に左右されたくない。DB が一時的に落ちているときに
        アプリのコンテナまで再起動されると復旧が遅れる。
        「アプリが生きているか」と「DB に繋がるか」は別の関心事として分ける。

    引数 db について:
        DbSession は Annotated[Session, Depends(get_db)] の別名。
        この引数を書くだけで、get_db がセッションを作って渡し、
        レスポンスを返した後に閉じてくれる。

    text() を使う理由:
        SQLAlchemy は通常モデル経由でクエリを組み立てるが、
        SELECT 1 のような生の SQL を実行したい場合は text() で包む必要がある。
        文字列をそのまま渡すのを禁止することで、
        意図しない SQL 文字列の組み立て（SQL インジェクション）を防いでいる。
    """
    try:
        # 接続が生きているかの確認。最も軽いクエリ
        db.execute(text("SELECT 1"))
        # alembic_version には適用済みリビジョンが 1 行だけ入っている
        revision = db.execute(text("SELECT version_num FROM alembic_version")).scalar_one_or_none()
    except SQLAlchemyError as exc:
        # DB が落ちている、またはマイグレーションが未適用の場合。
        # 500（サーバー内部のバグ）ではなく 503（一時的に利用不可）を返す。
        # 503 は「あとで再試行すれば回復しうる」という意味を持つ
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="database is not ready (未接続、またはマイグレーション未適用)",
        ) from exc

    return DatabaseHealthResponse(status="ok", migration_revision=revision)
