"""オブジェクトストレージ（S3 互換）にファイルを置く・取り出す・消す。

仕様は docs/specs/storage.md §5、仕組みと選定理由は docs/07-storage.md。

このファイルは FastAPI に依存させない（STG-06）:
    名刺画像の OCR（#24）や録音の文字起こしは worker（HTTP を通らない別プロセス）で動く。
    worker からも同じ関数で画像や音声を取り出せるようにするため、
    HTTP のステータスコードへの変換は呼び出し側（routes）に任せる。

使い方:
    put_object("cards/42/image.jpg", data, content_type="image/jpeg")
    stored = get_object("cards/42/image.jpg")   # stored.data, stored.content_type
    delete_object("cards/42/image.jpg")

バケットを作る（README のセットアップ手順）:
    uv run python -m app.core.storage
"""

from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import Settings, get_settings

# types-boto3（開発用の型定義）は型チェックのときだけ使う。
# 実行時には入っていなくても動くように、TYPE_CHECKING の中で import する
if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

# S3 が「無い」ことを表すエラーコード。
# GetObject は NoSuchKey、HeadObject / HeadBucket は本文が無いため HTTP の "404" で返ってくる
_NOT_FOUND_CODES = {"NoSuchKey", "NoSuchBucket", "404"}

# ストレージに繋がらない・設定が誤っているときに botocore が送出する例外の組。
#
# 2 系統ある:
#   BotoCoreError … 接続できない・時間切れなど、通信そのものの失敗
#   ClientError   … ストレージが応答したがエラーだった（認証の誤り、バケットが無い など）
#
# ここに置いている理由:
#   botocore を知っているのはこのモジュールだけにする。
#   route 側は「この組を捕まえて 503 にする」とだけ書けばよく、
#   捕まえる例外が増えたときに直すのが 1 か所で済む
#   （以前は名刺画像と録音の route に同じ組が複製されていた）。
#
# キーが無い場合だけは ObjectNotFoundError として区別される（STG-09）。
CONNECTION_ERRORS = (BotoCoreError, ClientError)


class ObjectNotFoundError(Exception):
    """指定したキーのオブジェクトが無いことを表す。

    「無い」は正常な状態の 1 つ（まだアップロードされていない など）なので、
    つながらない・認証の誤りといった障害とは別の例外にする（STG-09、docs/07-storage.md §6）。
    """


@dataclass(frozen=True)
class StoredObject:
    """ストレージから取り出したオブジェクト。

    frozen=True で、作った後に中身を書き換えられないようにしている。
    """

    data: bytes
    content_type: str


def get_client(settings: Settings) -> "S3Client":
    """S3 のクライアントを返す。接続先と鍵が同じなら、同じクライアントを使い回す（STG-07）。

    なぜ使い回すのか:
        クライアントを作ると、API の定義の読み込みや接続の準備が走る。
        リクエストのたびに作ると遅いので、DB の engine と同じく 1 つを使い回す。

    Settings ではなく接続に必要な値の組でキャッシュする理由:
        @cache は引数をキーにするため、引数がハッシュ化できる必要がある。
        pydantic の Settings はハッシュ化できない（値を書き換えられるモデルのため）。
        また、バケット名だけが違う設定でクライアントを作り直す必要もない。
    """
    return _create_client(
        settings.storage_endpoint_url,
        settings.storage_access_key,
        settings.storage_secret_key,
        settings.storage_region,
    )


@cache
def _create_client(endpoint_url: str, access_key: str, secret_key: str, region: str) -> "S3Client":
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=region,
        config=Config(
            # パス形式（http://localhost:9000/<バケット>/<キー>）でアクセスする。
            # 既定の仮想ホスト形式（http://<バケット>.localhost:9000/<キー>）は、
            # ローカルではバケット名入りのホスト名を引けないことがある（docs/07-storage.md §5.1）
            s3={"addressing_style": "path"},
            signature_version="s3v4",
            # ストレージが応答しないとき、リクエストがいつまでも止まらないようにする
            connect_timeout=5,
            read_timeout=30,
            # 一時的なエラーは自動で再試行する（standard は AWS が推奨する再試行の方式）
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


def _is_not_found(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") in _NOT_FOUND_CODES


def put_object(
    key: str, data: bytes, *, content_type: str, settings: Settings | None = None
) -> None:
    """オブジェクトを置く。同じキーがあれば上書きする。

    content_type を必須にしている理由:
        省略すると binary/octet-stream として保存され、ブラウザで画像として表示されない。
        何のファイルかを知っているのは呼び出し側なので、必ず指定してもらう。
    """
    settings = settings or get_settings()
    get_client(settings).put_object(
        Bucket=settings.storage_bucket, Key=key, Body=data, ContentType=content_type
    )


def get_object(key: str, *, settings: Settings | None = None) -> StoredObject:
    """オブジェクトを取り出す。無ければ ObjectNotFoundError を送出する。

    つながらない・認証の誤りなどは、botocore の例外をそのまま送出する（STG-09）。
    """
    settings = settings or get_settings()
    try:
        response = get_client(settings).get_object(Bucket=settings.storage_bucket, Key=key)
    except ClientError as exc:
        if _is_not_found(exc):
            raise ObjectNotFoundError(key) from exc
        raise
    # Body はストリーム（少しずつ読める入れ物）。read() で全部をバイト列として読む
    with response["Body"] as body:
        data = body.read()
    return StoredObject(data=data, content_type=response.get("ContentType", ""))


def delete_object(key: str, *, settings: Settings | None = None) -> None:
    """オブジェクトを消す。無くてもエラーにしない。

    S3 の DeleteObject は、キーが無くても成功を返す決まりになっている。
    「消えている状態にする」操作なので、何度呼んでも結果は同じ（冪等）。
    """
    settings = settings or get_settings()
    get_client(settings).delete_object(Bucket=settings.storage_bucket, Key=key)


def ensure_bucket(*, settings: Settings | None = None) -> bool:
    """バケットが無ければ作る。作った場合は True、既にあった場合は False を返す。"""
    settings = settings or get_settings()
    client = get_client(settings)
    try:
        client.head_bucket(Bucket=settings.storage_bucket)
    except ClientError as exc:
        if not _is_not_found(exc):
            raise
    else:
        return False

    try:
        client.create_bucket(Bucket=settings.storage_bucket)
    except ClientError as exc:
        # 確かめてから作るまでの間に、他の誰かが作った場合
        if exc.response.get("Error", {}).get("Code") in {
            "BucketAlreadyOwnedByYou",
            "BucketAlreadyExists",
        }:
            return False
        raise
    return True


if __name__ == "__main__":
    # uv run python -m app.core.storage で、設定のバケットを作る（STG-11）
    current = get_settings()
    created = ensure_bucket(settings=current)
    message = "を作成しました" if created else "は既にあります"
    print(f"バケット {current.storage_bucket} {message}（{current.storage_endpoint_url}）")
