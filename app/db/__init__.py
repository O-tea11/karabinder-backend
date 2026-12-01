"""データベースへの接続を管理する層。

| ファイル | 役割 |
|---|---|
| base.py | DeclarativeBase を継承した Base クラス(全モデルの親) |
| engine.py | engine と SessionLocal の生成(接続プールの設定) |
| session.py | get_db(Depends で注入する DB セッション。終了時に必ず閉じる) |

models/ と分ける理由: 「どこの DB にどう繋ぐか(接続設定)」と
「どんなテーブルがあるか(テーブル定義)」は変更の理由が異なる。
接続設定は環境ごとに変わり、テーブル定義は機能追加で変わる。
また Base を独立させないと、models 同士が互いを import して循環する。
"""
