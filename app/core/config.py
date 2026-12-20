"""アプリ全体の設定値を環境変数から読み込む。

このファイルがやっていること:
    環境変数（および .env ファイル）を読み、型を検証して Settings オブジェクトにする。

なぜ os.environ を直接使わないのか:
    os.environ["APP_NAME"] は常に str を返すため、数値や真偽値は自分で変換する
    必要があり、設定ミスは「実行中に初めて」判明する。
    pydantic-settings を使うと、起動した時点で型を検証して落ちるので、
    設定ミスを本番稼働中ではなくデプロイ時に発見できる。
"""

from functools import lru_cache
from typing import Literal, Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# ローカル開発とテストのためだけの JWT 署名鍵。
# 鍵を用意しなくても手元で動かせるようにするための値で、秘密ではない（リポジトリに載っている）。
# local 以外の環境でこの値のまま起動しようとすると、Settings の検証で止まる（AUTH-18）。
DEFAULT_JWT_SECRET_KEY = "local-development-only-jwt-secret-key-do-not-use-in-production"

# ローカルの RustFS（docker-compose.yml の storage サービス）のシークレットキー。
# JWT の鍵と同じく秘密ではなく、local 以外の環境では使えない（STG-03）。
DEFAULT_STORAGE_SECRET_KEY = "karabinder-local-storage-secret"


class Settings(BaseSettings):
    """環境変数から読み込む設定値。

    BaseSettings を継承すると、各フィールドの値が次の優先順で探される。

        1. 環境変数（例: APP_NAME=...）
        2. .env ファイルの記述
        3. ここに書いたデフォルト値

    フィールド名は小文字だが、環境変数は大文字で書いてよい（大文字小文字を区別しない）。
    """

    model_config = SettingsConfigDict(
        # 読み込む .env ファイル。存在しなくてもエラーにはならない
        env_file=".env",
        env_file_encoding="utf-8",
        # .env に Settings で定義していないキーが書かれていても無視する。
        # "forbid" にすると未知のキーでエラーになるが、ワーカー用の設定などを
        # 同じ .env に同居させたいため ignore にしている
        extra="ignore",
        # 空の値（JWT_SECRET_KEY= のように = の後ろが空）を「未設定」として扱い、既定値を使う。
        # .env.example には秘密の値を書かず、キー名だけを置いている。
        # それをコピーしただけの .env で、空文字が設定されて検証エラーになるのを防ぐ
        env_ignore_empty=True,
    )

    app_name: str = "Karabinder API"

    # Literal にすると、この 3 つ以外の値を書いたときに起動時点で落ちる。
    # str にしてしまうと "prodcution" のような打ち間違いに気づけない
    environment: Literal["local", "staging", "production"] = "local"

    # CORS で許可するオリジン。
    # default_factory を使う理由: リストのような変更可能なオブジェクトを
    # デフォルト値に直接書くと、全インスタンスで同じリストを共有してしまう
    # （Python の「可変デフォルト引数」と同じ問題）。呼ばれるたびに
    # 新しいリストを作る関数を渡すことで、これを避ける。
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:8081", "http://localhost:19006"],
    )

    # PostgreSQL への接続先。
    #
    # URL の読み方:
    #   postgresql+psycopg://karabinder:karabinder@localhost:5432/karabinder
    #   ─────────┬──────── ─────┬──── ─────┬──── ────┬──── ─┬── ────┬─────
    #            方言+ドライバ   ユーザー   パスワード  ホスト  ポート  DB 名
    #
    # なぜ psycopg（3 系）を使うのか:
    #   PostgreSQL に接続するドライバには psycopg2 と psycopg（3 系）がある。
    #   psycopg2 は長く使われてきたが開発が落ち着いており、psycopg 3 は
    #   非同期（async）に対応し、サーバー側プリペアドステートメントなどの
    #   新しい機能を持つ。将来 async に移行する可能性を残すため 3 系を選んだ。
    #   SQLAlchemy 2.0 も psycopg 3 を正式にサポートしている。
    #
    # デフォルト値を書いている理由:
    #   docker-compose.yml の設定と一致させてあるので、.env が無くても
    #   ローカルでは動く。本番では必ず環境変数 DATABASE_URL で上書きする
    #   （パスワードをリポジトリに置かないため）。
    database_url: str = "postgresql+psycopg://karabinder:karabinder@localhost:5432/karabinder"

    # アクセストークン（JWT）の署名鍵。仕様は docs/specs/auth.md §7。
    #
    # この鍵が漏れると、誰でも好きなユーザーのトークンを作れてしまう。
    # 本番では `openssl rand -hex 32` などで作った値を環境変数で渡す。
    #
    # min_length=32 の理由:
    #   HS256 の鍵は 256 ビット（32 バイト）以上が求められる（RFC 7518 §3.2）。
    #   短い鍵は総当たりで当てられる。
    jwt_secret_key: str = Field(default=DEFAULT_JWT_SECRET_KEY, min_length=32)

    # アクセストークンの有効期限（分）。既定は 7 日。
    # 期限を長くした理由と、そのトレードオフは docs/06-auth.md §4.6。
    # 上限を 30 日にしているのは、設定ミスで「事実上無期限」のトークンを出さないため
    access_token_expire_minutes: int = Field(default=60 * 24 * 7, ge=1, le=60 * 24 * 30)

    # ---- オブジェクトストレージ（S3 互換）。仕様は docs/specs/storage.md §4 ----
    #
    # 名前を RUSTFS_ や S3_ ではなく STORAGE_ で始めているのは、本番で別の S3 互換の
    # サービスに替えても、設定の名前を変えずに済むようにするため（docs/07-storage.md §3）。
    # 既定値は docker-compose.yml の storage サービスに合わせてあり、.env が無くても動く。

    # S3 API の URL。ローカルでは docker compose で起動した RustFS
    storage_endpoint_url: str = "http://localhost:9000"
    storage_access_key: str = "karabinder"
    # local 以外の環境で既定値のまま起動しようとすると、下の検証で止まる（STG-03）
    storage_secret_key: str = DEFAULT_STORAGE_SECRET_KEY
    # S3 のバケット名の規則: 3〜63 文字、英小文字・数字・ハイフン、先頭と末尾は英小文字か数字
    storage_bucket: str = Field(default="karabinder", pattern=r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
    # S3 の署名に使うリージョン名。RustFS は値を問わないが、boto3 が必要とする
    storage_region: str = "us-east-1"

    # ---- ジョブキュー（Redis + RQ）。仕様は docs/specs/jobs.md §4 ----
    #
    # RQ がジョブを保存する Redis の URL。末尾の /0 は Redis の DB 番号（0〜15）。
    # テストは /15 を使い、開発中のジョブ（/0）を消さないようにしている。
    # rediss:// は TLS（暗号化）付きの接続。本番のマネージドサービスで使う
    redis_url: str = Field(default="redis://localhost:6379/0", pattern=r"^rediss?://")

    # ---- 文字起こし（faster-whisper）。仕様は docs/specs/transcription.md §3 ----
    #
    # 音声を外部に送らず、worker の中で処理する（Issue #25 のメモ、TRN-01）。
    # 会話には第三者の声が入るため、送り先を増やさない判断。

    # 使うモデル。large-v3-turbo は large-v3 を蒸留したもので、
    # 精度をほぼ保ったまま速い（docs/14-transcription.md §2）。
    # 小さいモデル（tiny・base・small）に替えると速くなるが精度が落ちる
    transcription_model: str = "large-v3-turbo"
    # モデルを置く場所。数 GB になるのでリポジトリには入れない（.gitignore の /models/）。
    # 既定を相対パスにしているのは、開発者ごとに同じ場所になるようにするため
    transcription_model_dir: str = "models/whisper"
    # 計算に使う装置。"cpu" か "cuda"。GPU がある環境では cuda にすると大幅に速くなる
    transcription_device: str = "cpu"
    # 計算の精度。int8 は CPU で速く、メモリも少ない（精度はわずかに落ちる）。
    # GPU では float16 が標準
    transcription_compute_type: str = "int8"
    # 音声の言語。社内の会話は日本語なので固定する。
    # 空にすると自動判定になるが、短い音声や雑音で外すことがあるため既定では指定する
    transcription_language: str = "ja"

    # ---- 要約（Ollama のローカル LLM）。仕様は docs/specs/summary.md §3 ----
    #
    # 文字起こしと同じ理由で、テキストも外部の API に送らない（SUM-01）。
    # 会話の中身は第三者の個人情報を含むため、送り先を増やさない。

    # Ollama の接続先。docker compose で同じ機械に立てたものを指す。
    # 外部の事業者のホストは設定しない（設定できてしまうが、運用でそうしない。SUM-04）
    ollama_url: str = "http://localhost:11434"
    # 要約に使うモデル（SUM-05）。
    #
    # 7b にしている理由:
    #   3b（約 2 GB）で実機確認したところ、分割して要約しても、
    #   まとめの段で後半の内容が落ちた（docs/18-summary.md §7）。
    #   指示に従う力はモデルの大きさに素直に効くため、7b（約 4.7 GB）を既定にする。
    #
    # 思考過程を出すモデル（thinking）を避ける理由:
    #   考えた内容まで生成するため、CPU では待ち時間が数倍になる。
    #
    # 遅すぎる機械では SUMMARY_MODEL=qwen2.5:3b に下げられる（質は落ちる）。
    # GPU があるなら、より大きいモデルにできる
    summary_model: str = "qwen2.5:7b"
    # モデルに渡す文字起こしの上限（文字数）。超える分は中間を省く（SUM-10）。
    #
    # 12000 にしている理由:
    #   10 分の会話の文字起こしが約 3,400 文字だった（docs/18-summary.md §7 の実測）。
    #   12000 文字はその 3.5 倍で、30 分前後の会話までは丸ごと渡せる。
    #   録音の上限は 50 分ぶん（AUD-07）なので、それを超える会話では中間が省かれる。
    #   要約は分割して作る（SUM-10）ので、上限を上げると回数が増えて遅くなる。
    #   「よくある長さの会話は丸ごと、極端に長いものは中間を省く」という線引き。
    #
    #   広げるほど CPU での処理は遅くなる（読む量に比例する）。
    #   遅すぎる場合は、この値を下げるか、小さいモデルに替える
    summary_max_input_chars: int = 12000
    # Ollama への 1 回のリクエストの上限（秒）。
    # CPU での生成は遅いので長めにするが、ジョブの上限（30 分）より短くする。
    # ここが無いと、Ollama が応答しなくなったときにジョブが固まったままになる
    summary_request_timeout_seconds: int = 600

    # ---- ベクトル（埋め込み）。仕様は docs/specs/embeddings.md §2 ----
    #
    # 接続先は要約と同じ OLLAMA_URL を使う（EMB-02）。会話の中身を外に出さない理由も同じ。
    #
    # 要約のモデルと分けている理由:
    #   文章を生成するモデル（qwen2.5）と、文章をベクトルにするモデルは別物で、
    #   1 つのモデルで両方はできない。
    #
    # bge-m3 にしている理由（docs/22-embeddings.md §2）:
    #   日本語を含む多言語向けで、約 1.2 GB と CPU でも動かせる大きさのため。
    #
    # 変えるときの注意:
    #   出力の次元数（app/core/embeddings.py の EMBEDDING_DIMENSIONS）が違うモデルにすると、
    #   ジョブは保存せずに失敗する（EMB-04）。列の型も変えるマイグレーションが要る
    embedding_model: str = "bge-m3"

    # ---- 意味検索（GET /search）。仕様は docs/specs/search.md §3 ----
    #
    # 返す名刺の近さ（コサイン類似度）の下限（SRCH-09）。
    #
    # 0.55 にしている根拠（bge-m3 での実測。docs/23-semantic-search.md §3）:
    #   関係のある課題は 0.58〜0.91、関係の無い検索語（「ゴルフが好きな人」）は
    #   最高でも 0.45 だった。
    #   0.55 なら、関係の無い検索語で 0 件になり、関係のあるものは残る。
    #   上げると取りこぼしが増え、下げると何を探しても誰かが出てくる。
    #   埋め込みモデルを変えたら、値の幅も変わるので測り直す
    search_min_similarity: float = 0.55
    # 検索語を Ollama でベクトルにするときの、1 回のリクエストの上限（秒。SRCH-14）。
    #
    # ジョブ向けの summary_request_timeout_seconds（600 秒）と分けている理由:
    #   検索は利用者が画面で待っている。しかも待つ間、リクエストは DB の接続を抱えたままになる。
    #   Ollama が要約の生成で塞がっているときに 10 分待つと、同時に何件か来ただけで
    #   接続が尽き、検索と関係の無い API まで止まる。短く切り上げて 503 を返す。
    #
    # 30 秒にしている理由:
    #   モデルがまだ読み込まれていないと、最初の 1 回に 20 秒ほどかかる
    #   （docs/23-semantic-search.md §5）。
    #   それより短いと、起動直後の最初の検索が必ず失敗する
    search_request_timeout_seconds: int = 30
    # 課題をグループにまとめるときの、グループ同士の近さの下限（docs/specs/clusters.md CLU-05）。
    #
    # 0.70 にしている理由（本物の bge-m3 で測った。docs/24-pain-point-clusters.md §3）:
    #   0.65 では「採用が進まない」と「資金繰りが厳しい」が同じグループに入った。
    #   0.70 なら、採用の話・資金の話がそれぞれ別のグループになり、混ざらなかった。
    #   0.75 では「資金繰りが厳しい」と「銀行の融資が下りない」まで分かれた
    cluster_min_similarity: float = 0.70

    @model_validator(mode="after")
    def _forbid_default_secrets_outside_local(self) -> Self:
        """local 以外の環境で、既定の秘密の値のまま起動させない（AUTH-18、STG-03）。

        なぜ model_validator なのか:
            「environment が local 以外なら」という、2 つのフィールドにまたがる条件を
            確かめる必要がある。1 つのフィールドだけを見る field_validator では書けない。
            mode="after" にすると、各フィールドの型の検証が終わった後に呼ばれる。

        ここで例外を出すと、Settings() を作る時点（＝アプリの起動時）で止まる。
        本番で「既定の鍵のまま動いていた」という事故を、動き出す前に防げる。
        """
        if self.environment == "local":
            return self
        # 両方とも既定値のときに 1 つずつ直す手間を省くため、まとめて報告する
        problems = []
        if self.jwt_secret_key == DEFAULT_JWT_SECRET_KEY:
            problems.append("JWT_SECRET_KEY（`openssl rand -hex 32` などで作った値を設定する）")
        if self.storage_secret_key == DEFAULT_STORAGE_SECRET_KEY:
            problems.append("STORAGE_SECRET_KEY（ストレージのサービスで発行した値を設定する）")
        if problems:
            raise ValueError(
                "local 以外の環境で、次の設定が既定値のままです: " + "、".join(problems)
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """設定を読み込んで返す（2 回目以降はキャッシュを返す）。

    なぜ関数にするのか:
        モジュールの読み込み時に settings = Settings() としてしまうと、
        import した瞬間に .env を読もうとするため、テストで設定を差し替えられない。
        関数にしておけば、FastAPI の Depends(get_settings) 経由で注入でき、
        テスト時は app.dependency_overrides で別の Settings に差し替えられる。

    なぜ @lru_cache を付けるのか:
        .env の読み込みとファイル I/O をリクエストごとに繰り返さないため。
        引数のない関数に付けると、実質シングルトンとして振る舞う。
    """
    return Settings()
