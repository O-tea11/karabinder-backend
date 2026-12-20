"""再送の判定に使う「入力の照合値」を作る（#68）。

仕様は docs/specs/idempotency.md §4.1、理由は docs/28-idempotency.md。

ここに置いている理由:
    DB も HTTP の応答も関係しない計算なので、app/core/ に置く
    （app/core/draft_message.py・app/core/classification.py と同じ扱い）。
"""

import hashlib
import json
from typing import Any
from uuid import UUID

from fastapi import Request
from starlette.datastructures import UploadFile

# 集合として扱う項目（並び順を無視して比較する。IDEM-12）。
# 参加名刺は「誰が参加したか」であって順番に意味が無いため、
# 並べ替えてから照合しないと、同じ操作が別の入力に見える
_SET_LIKE_FIELDS = frozenset({"participant_card_ids", "card_ids", "expected_card_ids"})

# ファイルの中身を読む単位。
# 一度に全部をメモリに載せない理由: 録音は 100 MB 近くになりうる（AUD-02）
_CHUNK_SIZE = 1024 * 1024


def normalize_key(value: str) -> str | None:
    """キーを UUID の標準の書き方に揃えて返す。UUID でなければ None（IDEM-10）。

    形を確かめる理由:
        端末 ID や会話 ID をそのまま使われると、別の操作が同じキーになり、
        「2 回目の登録が 1 回目の結果で上書きされる」ことが起きる。
        UUID に限ることで、操作ごとに新しく発行されたことをある程度期待できる。

    確かめるだけでなく、書き直して返す理由（セルフレビューで気づいた）:
        Python の UUID() は、同じ値をいくつもの書き方で受け付ける。
            urn:uuid:12345678-1234-5678-1234-567812345678  （45 文字）
            {12345678-1234-5678-1234-567812345678}         （38 文字）
            12345678123456781234567812345678               （32 文字、ハイフン無し）
        受け取った文字列をそのまま保存すると、36 文字の列（key）に入らず
        500 になる。また、同じ UUID を違う書き方で送られたときに
        「別のキー」と判定され、二重に登録されてしまう。
        標準の書き方（ハイフン入り 36 文字）に揃えてから使う。

    UUID(value) を使う理由:
        自分で正規表現を書くより、標準ライブラリに判断させる方が確実。
        版（v4 など）までは確かめない。端末が何版を使うかはこちらで決められない。
    """
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _canonical(value: Any) -> Any:
    """JSON の値を、比較しやすい形に揃える（IDEM-12）。

    何をするか:
        - 辞書は、中の値を同じ規則で揃える（項目名の並べ替えは json.dumps に任せる）
        - 集合として扱う項目（_SET_LIKE_FIELDS）の配列は並べ替える
        - それ以外の配列は順番を保つ（メモの並びなど、順番に意味があるものがあるため）
    """
    if isinstance(value, dict):
        canonical: dict[str, Any] = {}
        for name, item in value.items():
            if name in _SET_LIKE_FIELDS and isinstance(item, list):
                canonical[name] = sorted(_canonical(element) for element in item)
            else:
                canonical[name] = _canonical(item)
        return canonical
    if isinstance(value, list):
        return [_canonical(element) for element in value]
    return value


def fingerprint_json(body: bytes) -> str:
    """JSON の本文から照合値を作る。

    そのままハッシュしない理由（IDEM-12）:
        同じ内容でも、項目の順番や空白の入れ方でバイト列は変わる。
        送り直しのたびにクライアントが同じ文字列を作る保証は無いので、
        一度読み込んでから、項目名を並べ替え・空白を詰めた形に揃えて比べる。

    JSON として読めない本文:
        そのままのバイト列をハッシュする。どのみち処理は 422 で止まるが、
        「同じキーで違う入力」を 409 にできるようにしておく。
    """
    try:
        parsed = json.loads(body or b"{}")
    except json.JSONDecodeError:
        return hashlib.sha256(body).hexdigest()
    normalized = json.dumps(
        _canonical(parsed),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


async def fingerprint_form(request: Request) -> str:
    """multipart（ファイル付き）の本文から照合値を作る（IDEM-12）。

    バイト列をそのままハッシュしない理由:
        multipart は境界の文字列（boundary）を毎回ランダムに作るので、
        同じファイルを送り直してもバイト列は別物になる。
        項目名・値・ファイルの中身だけを順番を揃えて並べ、そこから作る。

    ファイル名を含めない理由:
        端末によっては送り直しのたびに別の名前が付く（一時ファイル名など）。
        同じ音声を送っているのに別の操作と判定されると、二重に保存される。

    ファイルを読んだあとに seek(0) する理由:
        このあと route が同じファイルを読んで保存する。読み終わった位置のままだと
        中身が空に見える。
    """
    form = await request.form()
    digest = hashlib.sha256()
    for name in sorted(form.keys()):
        digest.update(name.encode("utf-8"))
        value = form[name]
        if isinstance(value, UploadFile):
            while chunk := await value.read(_CHUNK_SIZE):
                digest.update(chunk)
            await value.seek(0)
        else:
            digest.update(value.encode("utf-8"))
    return digest.hexdigest()


async def request_fingerprint(request: Request) -> str:
    """リクエストの入力から照合値を作る（IDEM-12）。

    JSON と multipart で作り方を分ける。どちらでもない場合は、
    本文の バイト列をそのまま使う。

    本文を読んでも route が読めなくならない理由:
        Starlette は一度読んだ本文を覚えていて（Request._body）、
        route の側が読むときはその写しを返す。
        multipart も同じで、解析した結果（Request._form）を覚えている。
    """
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("multipart/form-data"):
        return await fingerprint_form(request)
    body = await request.body()
    if content_type.startswith("application/json") or not content_type:
        return fingerprint_json(body)
    return hashlib.sha256(body).hexdigest()
