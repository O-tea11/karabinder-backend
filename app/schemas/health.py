"""疎通確認（/health）のレスポンススキーマ。"""

from typing import Literal

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    """GET /health が返す JSON の形。

    このクラスを書くことで、次の 3 つが同時に決まる。

        1. 実際に返る JSON の形（定義にない項目は返らない）
        2. OpenAPI 仕様のスキーマ（/docs に表示され、フロントの型生成に使われる）
        3. 戻り値の検証（違う形を返そうとするとサーバー側でエラーになる）

    Field の description は OpenAPI にそのまま載るため、
    フロント担当が /docs を読んだときの説明文になる。
    """

    status: Literal["ok"] = Field(description="サーバーが応答できる状態なら 'ok'")
    app_name: str = Field(description="設定されているアプリ名")
    environment: str = Field(description="実行環境（local / staging / production）")
