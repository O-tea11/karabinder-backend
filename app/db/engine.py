"""DB への接続（engine）とセッションの工場（SessionLocal）を作る。

engine と Session の違い:
    engine   = DB への接続をまとめて管理する人（接続プールを持つ）。アプリに 1 つ。
    Session  = 1 回の処理の中で DB とやり取りする単位。リクエストごとに作る。

なぜ接続を使い回すのか（接続プール）:
    PostgreSQL への接続はそのたびに TCP 接続と認証が走るため、
    1 回あたり数ミリ秒かかる。リクエストごとに繋ぎ直すと無駄が大きい。
    engine は作った接続を保持して再利用する（これが「プール」）。
"""

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings

settings = get_settings()

# DB への接続を管理する engine。モジュールの読み込み時に 1 つだけ作る。
engine = create_engine(
    settings.database_url,
    # 使う前に接続が生きているか確認する。
    # 長時間アイドルだった接続が DB 側や途中のネットワーク機器に切られていると、
    # 次のクエリで「サーバーが接続を閉じました」というエラーになる。
    # これを有効にすると、切れていた場合に自動で繋ぎ直す。
    pool_pre_ping=True,
    # プールが保持する接続の数。超えた分は max_overflow の範囲で一時的に作られる。
    # 文字起こしワーカーと API が同じ DB を使うため、合計が PostgreSQL の
    # max_connections（既定 100）を超えないよう控えめにしておく。
    pool_size=5,
    max_overflow=10,
    # True にすると実行される SQL が全部ログに出る。学習中は便利だが
    # 出力が多いので、必要なときだけ環境変数で切り替えられるようにする方がよい
    echo=False,
)

# Session を作るための工場。SessionLocal() と呼ぶと新しい Session ができる。
SessionLocal = sessionmaker(
    bind=engine,
    # commit した後にオブジェクトの内容を破棄しない設定。
    # 既定の True だと、commit 後に card.id を読もうとした瞬間に
    # DB へ再問い合わせが走り、レスポンスを返した後だとエラーになる。
    # API では commit 後に作成結果を返したいので False にする。
    expire_on_commit=False,
    # 自動でフラッシュ（保留中の変更を DB へ送る）するかどうか。
    # True（既定）のままにすると、クエリのタイミングで暗黙に INSERT が走る。
    # 明示的に flush/commit する方が、いつ DB に書かれるか追いやすい。
    autoflush=False,
)
