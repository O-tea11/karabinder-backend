"""エンドポイントの定義。1 ファイル 1 リソースを基本とする。

| ファイル | 担当 |
|---|---|
| health.py | /health (疎通確認) |
| cards.py | /cards (名刺) |
| conversations.py | /conversations (会話記録) |

各ファイルで APIRouter を作り、main.py でまとめて登録する。

    # cards.py
    router = APIRouter(prefix="/cards", tags=["cards"])

prefix を付けることで各関数では "" や "/{card_id}" だけを書けばよく、
URL の変更が 1 箇所で済む。tags は /docs 上でエンドポイントを
グループ化する見出しになる。

将来このファイル(__init__.py)に、全ルーターを束ねた api_router を置く予定。
main.py が個々のファイルを知らなくて済み、ルーターの追加が 1 行で終わる。
"""
