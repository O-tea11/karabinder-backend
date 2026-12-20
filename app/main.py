"""FastAPI アプリケーションの入口。

このファイルがやっていること:
    1. FastAPI のインスタンスを作る
    2. CORS の設定（ブラウザから叩けるようにする）を追加する
    3. エンドポイントをまとめた api_router を登録する

起動方法:
    uv run fastapi dev app/main.py     # 開発用（コード変更で自動再起動）
    uv run uvicorn app.main:app        # 明示的に ASGI サーバーを指定する場合

FastAPI 自体はポートを開かない。実際に TCP 接続を受け付けるのは
ASGI サーバー（uvicorn）の役目で、FastAPI は「リクエストが来たらこう返す」
というルールの集まりを提供している。
"""

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from app.api.idempotency import IdempotencyResponse
from app.api.routes import api_router
from app.core.config import get_settings


def create_app() -> FastAPI:
    """FastAPI アプリを組み立てて返す。

    なぜモジュール直下に書かず関数にするのか（アプリケーションファクトリ）:
        テストのたびに独立したアプリを作れるようにするため。
        モジュール直下で 1 個だけ作ると、あるテストで入れた
        dependency_overrides（依存の差し替え）が次のテストにも残り、
        テストの実行順で結果が変わる事故が起きる。
    """
    settings = get_settings()

    app = FastAPI(
        # title と version はそのまま OpenAPI の情報になり、/docs の見出しになる
        title=settings.app_name,
        version="0.1.0",
        description="名刺と、その場で交わした会話の記録を管理する API",
    )

    # CORS（Cross-Origin Resource Sharing）の設定。
    # ブラウザは「表示中のページと違うオリジンへの通信」を既定で拒否する。
    # Expo Web やブラウザの /docs から API を叩くには、サーバー側が
    # 「このオリジンからは許可する」というヘッダを返す必要がある。
    # add_middleware は全リクエストの前後に処理を挟む仕組み。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        # ブラウザは既定で、安全な 6 つ以外のレスポンスヘッダを JavaScript に見せない。
        # Retry-After は再送の待ち時間（#68。IDEM-14）なので、クライアントが
        # 読めないと仕様どおりに待てない（Expo Web から使う経路で効く）
        expose_headers=["Retry-After"],
    )

    # 再送（#68）で「もう答えが決まっている」場合の応答を返すハンドラ。
    #
    # 依存関係（app/api/idempotency.py）は route に渡す値しか返せないため、
    # 完了済みの再送や 409 を、組み立て済みの応答を持った例外として投げる。
    # ここでその中身をそのまま返す（docs/specs/idempotency.md IDEM-13・IDEM-16）。
    @app.exception_handler(IdempotencyResponse)
    async def _idempotency_response(_: Request, exc: IdempotencyResponse) -> Response:
        return exc.response

    # エンドポイントを登録する。api_router 側で束ねているので 1 行で済む。
    app.include_router(api_router)

    return app


# uvicorn が探す対象（app.main:app の "app"）。
# fastapi dev / uvicorn はこの変数を見つけてサーバーに載せる。
app = create_app()
