# 学習ドキュメント一覧

このディレクトリには、名刺管理アプリ（会話メモ付き）のバックエンドを作りながら
各技術を理解するための学習メモを置いていきます。

| No. | ドキュメント | 内容 |
|---|---|---|
| 01 | [FastAPI まとめ](./01-fastapi.md) | バックエンドフレームワークの選定理由、Starlette / Pydantic / ASGI、依存性注入、async の使い分け |
| 02 | [初期構成の設計](./02-project-structure.md) | ディレクトリ構成、各層の責務、ツール選定（uv / Ruff / mypy / Docker）、Phase 分け |
| 03 | [Phase 1: 最小の骨組み](./03-phase1-skeleton.md) | pyproject.toml の構成、設定の読み込み、`/health` の実装、テストと CI、詰まった点 |
| 04 | [Phase 2: DB 接続とマイグレーション](./04-phase2-database.md) | engine と Session の役割、SQLAlchemy 2.0 のモデル定義、Alembic の仕組み、`/health/db` |
| 05 | [Phase 3: 名刺の CRUD API](./05-phase3-cards-crud.md) | Pydantic スキーマの使い分け、crud 層、ステータスコード、DB を汚さないテストの書き方 |
| 06 | [ユーザー登録とログイン（認証）](./06-auth.md) | パスワードのハッシュ化（Argon2id）、JWT、OAuth2 のフォーム形式、`get_current_user`、攻撃者にヒントを与えない工夫 |
| 07 | [オブジェクトストレージ（S3 互換）](./07-storage.md) | オブジェクトストレージの考え方、S3 互換、RustFS を選んだ理由（MinIO のメンテナンス終了）、boto3、テスト用バケット |
| 08 | [ジョブキュー（Redis + RQ）](./08-job-queue.md) | 重い処理を API から切り離す理由、キューの仕組み、RQ と Redis の選定、SimpleWorker を選んだ理由、ジョブの状態と TTL |
| 09 | [認可：自分の名刺だけを扱う](./09-authorization.md) | 認証と認可の違い、IDOR、持ち主を SQL の条件で絞る理由、他人のものに 404、Mass Assignment、外部キーと ON DELETE、既存データのマイグレーション |
| 10 | [Phase 4: 会話記録](./10-phase4-conversations.md) | 1 対多の表し方、外部キーと relationship、ON DELETE CASCADE と passive_deletes、NOT NULL の決め方、varchar と text |
| 11 | [名刺画像のアップロードと取得](./11-card-image.md) | multipart/form-data、画像の種類を先頭のバイト列で判定する理由、413 と 415、API が中継する方式と署名付き URL、キーの決め方、削除の順番 |
| 12 | [名刺の確認を依存関係にまとめる](./12-owned-card-dependency.md) | Depends による重複の解消、依存関係とパスパラメータ、OpenAPI への影響、検証の順番が変わった話 |
| 13 | [Phase 5: 会話の録音](./13-conversation-audio.md) | 先例をそのまま写す価値、列の改名とマイグレーション、m4a の判定とその限界、テストを「手元で動く分」に分ける |
| 14 | [Phase 6: 録音の文字起こし](./14-transcription.md) | 音声を外部に送らない理由、faster-whisper の選定、ジョブに ID だけ渡す理由、重い import を分ける、worker のセッションとテスト |
| 15 | [名刺画像の OCR と項目の抽出](./15-card-ocr.md) | OCR と YomiToku、重いライブラリを任意の依存にする方法、Protocol で差し替える設計、ルールでの抽出（NFKC・phonenumbers）、下書き、撮り直しと古いジョブ（条件付きの UPDATE） |
| 16 | [名刺と会話記録の CSV エクスポート](./16-csv-export.md) | CSV を選んだ理由、BOM と Excel の文字化け、RFC 4180 のクォート、CSV インジェクションの対策、最新の要約を 1 本の SQL で取る、日本時間での書き出し、会った期間での絞り込み（半開区間） |
| 17 | [名刺のタグ（多対多）](./17-card-tags.md) | 多対多と中間テーブル、複合主キー、タグをユーザーごとに持つ、INSERT ... ON CONFLICT で同時の重複を防ぐ、IN の副問い合わせでの絞り込み、名前の変更と削除（409 と一意制約の違反）、照合順序（collation） |
| 18 | [Phase 6: 文字起こしの要約](./18-summary.md) | テキストを外部に送らない判断、Ollama を HTTP で呼ぶ理由、CPU で動かすモデルの選び方、分割して要約してまとめる、繋がらないときは失敗させる |
| 19 | [Phase 6: 要約からタグと業界を自動で推定](./19-auto-tagging.md) | 「自動か」は付与の属性という判断、業界を候補で縛る理由、小さいモデルの出力の解釈、推定を 1 度だけにする記録、先読みを使う側に合わせる（CSV の件数テストが教えてくれた話） |
| 20 | [Phase 6: 会話からの課題の抽出](./20-pain-points.md) | 要約から抜き出す判断と諦めたもの、列ではなく別テーブルにする理由、lazy="selectin" で N+1 を防ぐ、小さいモデルの出力を整える、入れ替えと flush の順番、古い要約から作った結果を書かない |
| 21 | [Phase 6: お礼メールの文面を提案する](./21-draft-message.md) | 「保存しない」が待ち方を決める話、署名を書かせない理由、空の項目を「不明」と伝える、目的ごとに「書かないこと」を指示する |
| 22 | [Phase 6: 要約と課題のベクトルの保存](./22-embeddings.md) | ベクトル（埋め込み）と意味の近さ、外部に送らずローカルで変換する、列に持たせるか専用のテーブルか、deferred で一覧を重くしない、NULL を「作る必要がある」の印にする、変換の間に変わったものを保存しない |
| 23 | [Phase 6: 話した内容での名刺の意味検索](./23-semantic-search.md) | コサイン類似度とコサイン距離、名刺ごとに「いちばん近いもの」で比べる、UNION ALL と窓関数（row_number）、しきい値を実測で決める（とその限界）、近似の索引を使わない理由 |
| 24 | [Phase 6: 課題が似ている相手のグループ分け](./24-pain-point-clusters.md) | クラスタリングの選び方（k-means・HDBSCAN・階層）、平均連結と単連結、Lance–Williams の式、しきい値を「混ざる」と「取りこぼす」で決める、全部作り直すときの名前の使い回し、FOR NO KEY UPDATE |
| 25 | [Phase 6: 会話ごとのタグ](./25-conversation-tags.md) | 名刺のタグとの違い、語彙は共通でつながりは別にする理由、使われない列を先に作らない、出力に項目を足したときの先読み |

機能ごとの仕様書（API の入出力・DB の定義・テストで確かめること）は [specs/](./specs/README.md) にあります。

## 進め方

- 一度に完成させず、1 トピックずつ理解してから次に進む。
- 各ドキュメントには「何を実装しているか」「なぜそのライブラリか」「他の選択肢と比べた優位性」を必ず書く。
- プロジェクト全体の設計方針は別途共有されている設計メモを参照。
