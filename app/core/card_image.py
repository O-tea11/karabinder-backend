"""名刺画像の決まりごと（種類の判定・大きさの上限・ストレージのキー）。

仕様は docs/specs/card-image.md §2・§4、理由は docs/10-card-image.md §4・§6。

FastAPI にもストレージにも依存させない:
    「このバイト列は何の画像か」は純粋な計算なので、OCR の worker（#24）からも使える。
"""

# 大きさの上限（IMG-07）。スマホのカメラの写真は、HEIC で 1〜3 MB、JPEG で 3〜6 MB 程度。
# 余裕を見て 10 MB にする
MAX_IMAGE_BYTES = 10 * 1024 * 1024

# HEIF の入れ物（ftyp の後のブランド）のうち、受け付けるもの（IMG-09）。
# heic 系は HEVC で圧縮した画像（iPhone の標準）。mif1・msf1 は HEIF 全般を表すブランド
_HEIC_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx"}
_HEIF_BRANDS = {b"mif1", b"msf1"}


def detect_image_type(data: bytes) -> str | None:
    """先頭のバイト列（マジックナンバー）から画像の種類を判定し、Content-Type を返す。

    JPEG・PNG・HEIC・HEIF 以外は None。

    リクエストの Content-Type や拡張子を見ない理由（docs/10-card-image.md §4.1）:
        どちらも送る側が自由に書けるので、偽ることができる。
        ファイルの中身の先頭は、その形式で保存すれば必ずそうなる値なので、こちらで判定する。

    先頭しか見ていないので、後ろが壊れている画像は受け付けてしまう（仕様書 §1.2）。
    """
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    # HEIF は「箱（box）」を並べた形式で、最初の箱が ftyp（ファイルの種類）。
    #   0〜3 バイト目: 箱の長さ、4〜7 バイト目: "ftyp"、8〜11 バイト目: ブランド
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in _HEIC_BRANDS:
            return "image/heic"
        if brand in _HEIF_BRANDS:
            return "image/heif"
    return None


def card_image_key(card_id: int) -> str:
    """名刺画像のストレージ上のキー（IMG-02）。

    名刺ごとに 1 つに決めて、撮り直しでは同じキーに上書きする。
    アップロードのたびに新しいキーにすると、古い画像を消し損ねたときに
    誰にも参照されない名刺画像（個人情報）が残るため（docs/10-card-image.md §6）。
    """
    return f"cards/{card_id}/image"
