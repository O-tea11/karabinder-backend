"""エンドポイントの定義。1 ファイル 1 リソースを基本とする。

| ファイル | 担当 |
|---|---|
| health.py | /health (疎通確認) |
| auth.py | /auth (ユーザー登録・ログイン) |
| users.py | /users (ログイン中のユーザー) |
| cards.py | /cards (名刺) |
| jobs.py | /jobs (ジョブの状態) |
| conversations.py | 会話記録 (/cards/{id}/conversations と /conversations/{id}) |
| notes.py | メモ (/cards/{id}/notes と /notes/{id}) |
| participants.py | 会話の参加者 (/conversations/{id}/participants) |
| people.py | 人物 (/people/{id}) |
| exports.py | 書き出し (/exports/cards.csv) |
| tags.py | タグ (/tags と /cards/{id}/tags) |
| search.py | 意味検索 (/search) |
| clusters.py | 課題のグループ (/clusters) |
| next_actions.py | 次のアクション (/conversations/{id}/next-actions と /next-actions) |
| teams.py | チーム (/teams と /teams/me) |
| team_conversations.py | 共有範囲 (/conversations/{id}/sharing) と /team/conversations |

各ファイルで APIRouter を作り、このファイルの api_router にまとめて登録する。

    # cards.py
    router = APIRouter(prefix="/cards", tags=["cards"])

prefix を付けることで各関数では "" や "/{card_id}" だけを書けばよく、
URL の変更が 1 箇所で済む。tags は /docs 上でエンドポイントを
グループ化する見出しになる。

ここで api_router に束ねておく理由:
    main.py が個々のファイルを知らなくて済む。エンドポイントを追加するときに
    触るのはこのファイルだけで、main.py は変更しなくてよい。
"""

from fastapi import APIRouter

from app.api.routes import (
    auth,
    cards,
    clusters,
    conversations,
    exports,
    health,
    jobs,
    next_actions,
    notes,
    participants,
    people,
    search,
    tags,
    team_conversations,
    teams,
    users,
)

# アプリ全体のルーター。各ファイルのルーターをここに集約する。
api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(cards.router)
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(jobs.router)
api_router.include_router(conversations.router)
api_router.include_router(notes.router)
api_router.include_router(participants.router)
api_router.include_router(people.router)
api_router.include_router(exports.router)
api_router.include_router(tags.router)
api_router.include_router(search.router)
api_router.include_router(clusters.router)
api_router.include_router(next_actions.router)
api_router.include_router(teams.router)
api_router.include_router(team_conversations.router)
