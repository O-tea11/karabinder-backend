"""タグ（tags）の API 入出力スキーマ（docs/specs/tags.md §2.3・§3）。

    TagAttach  名刺にタグを付けるときの入力（POST /cards/{card_id}/tags）
    TagUpdate  タグの名前を変えるときの入力（PATCH /tags/{tag_id}）
    TagRead    出力

TagCreate ではなく TagAttach という名前にしている理由:
    この入力は「タグを作る」ではなく「名刺にタグを付ける」ためのもの。
    同じ名前のタグがあれば作らずにそれを使う（TAG-13）ので、Create と書くと誤解を招く。
"""

import unicodedata

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.tag import TAG_NAME_MAX_LENGTH


def normalize_tag_name(name: str) -> str:
    """タグの名前を正規化する（TAG-07）。保存・重複の判定・絞り込みのすべてで使う。

    NFKC について:
        Unicode の正規化の 1 つで、見た目が同じで符号が違う文字を揃える。
        全角の「ＶＩＰ」は半角の「VIP」に、半角カナの「ﾃﾝｼﾞｶｲ」は全角の「テンジカイ」になる。
        揃えないと、入力のしかたで別のタグができ、絞り込みで半分の名刺しか出てこない。
        OCR の抽出（app/ocr/extract.py）でも同じ正規化を使っている。

    strip を NFKC の後にする理由:
        全角の空白（U+3000）は NFKC で半角の空白になる。先に strip しても
        Python の strip は全角の空白も取り除くが、順番を NFKC → strip にしておけば
        「正規化した後に前後の空白が残らない」ことが確実になる。

    大文字と小文字は揃えない（TAG-09）:
        「IT」と「it」を同じにしたい場面より、思わぬ形で名前が変わる方が困るため。
    """
    return unicodedata.normalize("NFKC", name).strip()


class _TagNameInput(BaseModel):
    """タグの名前を受け取る入力に共通する部分。名前の正規化と検証を 1 か所にまとめる。

    付けるとき（TagAttach）と名前を変えるとき（TagUpdate）で、正規化や長さの決まりが
    食い違うと、「付けられない名前に変えられる」ことが起きる（TAG-33）。
    """

    # 長さの検証は、正規化した後の名前に対して validator で行う（TAG-08）。
    # Field の max_length は正規化する前の文字数で比べるので、
    # 「前後に空白が付いた 50 文字」のような入力を誤って断ってしまう
    name: str = Field(
        description="タグの名前。前後の空白を除き、NFKC で正規化される", examples=["展示会A"]
    )

    @field_validator("name")
    @classmethod
    def _normalize(cls, value: str) -> str:
        normalized = normalize_tag_name(value)
        if not normalized:
            raise ValueError("タグの名前を入力してください")
        if len(normalized) > TAG_NAME_MAX_LENGTH:
            raise ValueError(f"タグの名前は {TAG_NAME_MAX_LENGTH} 文字以内にしてください")
        return normalized


class TagAttach(_TagNameInput):
    """POST /cards/{card_id}/tags で受け取る入力。"""


class TagUpdate(_TagNameInput):
    """PATCH /tags/{tag_id} で受け取る入力。

    名前を必須にしている理由（他の Update と違って全項目が任意ではない理由）:
        タグが持つ項目は名前だけなので、「送られた項目だけを更新する」と、
        空の本文（{}）は何もしない要求になる。意味の無い要求は 422 で知らせる。
    """


class TagRead(BaseModel):
    """API が返すタグの形。

    created_at や owner_id を含めない理由:
        画面で要るのは表示する名前と、外すときに使う ID だけ。
        持ち主はログイン中のユーザー自身なので、返す意味がない。
    """

    model_config = ConfigDict(from_attributes=True)

    id: int = Field(description="タグの ID", examples=[1])
    name: str = Field(description="タグの名前", examples=["展示会A"])


class CardTagRead(TagRead):
    """名刺に付いたタグを返す形。手動か自動かを含む（ATG-21）。

    TagRead と分けている理由（ATG-22）:
        source は「この名刺へのこの付与」の属性で、タグそのものの属性ではない。
        GET /tags（タグの一覧）に source を出すと、
        「このタグ自体が自動で作られた」という別の意味に読めてしまう。

    from_attributes で読む相手:
        app/models/tag.py の CardTag。id と name は CardTag の property が
        タグの側から返す（docs/specs/auto-tagging.md §7）。
    """

    source: str = Field(
        description="タグの付き方。manual は人が付けたもの、auto は会話の要約から自動で付けたもの",
        examples=["auto"],
    )
