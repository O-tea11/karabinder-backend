"""録音の決まりごと（種類の判定・大きさの上限・ストレージのキー）。

仕様は docs/specs/conversation-audio.md §2・§4、理由は docs/13-conversation-audio.md。

名刺画像（app/core/card_image.py）と同じ作りにしてある。
FastAPI にもストレージにも依存させない:
    「このバイト列は何の音声か」は純粋な計算なので、
    文字起こしの worker（#25）からも使える。
"""

# 大きさの上限（AUD-07）。
#
# expo-audio が出力する m4a（AAC）は、品質の設定で 64〜128 kbps 程度。
# 128 kbps なら 1 分あたり約 1 MB なので、50 MB で約 50 分ぶんになる。
# 名刺交換の場の会話としては十分で、これを超えるものは
# 「録音を止め忘れた」を疑う方が自然。
#
# この上限は「1 回のリクエストでメモリに載る量」でもある。
# app/core/storage.py の put_object が bytes を受け取る作りなので、
# 上限ぶんのバイト列を一度メモリに持つことになる（docs/13-conversation-audio.md §5）。
# 長い録音を分割して送る方式は、必要になってから別 Issue で扱う。
MAX_AUDIO_BYTES = 50 * 1024 * 1024

# ISO 基本メディアファイル形式（m4a・mp4）の、受け付ける入れ物の種類（AUD-09）。
#
# expo-audio は m4a を出力する。m4a は「音声だけを入れた mp4」で、
# ftyp のブランドが M4A になる。端末や版によっては
# mp42・isom のような汎用のブランドで書かれることもあるため、
# よく使われるものを許している。
_ISO_AUDIO_BRANDS = {b"M4A ", b"M4B ", b"mp42", b"mp41", b"isom", b"iso2"}


def detect_audio_type(data: bytes) -> str | None:
    """先頭のバイト列（マジックナンバー）から音声の種類を判定し、Content-Type を返す。

    受け付けるのは m4a（AAC）・mp3・WAV で、それ以外は None。

    リクエストの Content-Type や拡張子を見ない理由:
        どちらも送る側が自由に書けるので、偽ることができる
        （名刺画像と同じ。docs/11-card-image.md §4.1）。
        ファイルの中身の先頭は、その形式で保存すれば必ずそうなる値なので、
        こちらで判定する。

    この判定の限界（仕様書 §1.2）:
        先頭しか見ていないので、後ろが壊れている音声は受け付けてしまう。
        また、mp4 の入れ物は映像にも使われるため、
        「音声だけが入っているか」はここでは分からない。
        中身まで調べるには音声を復号する必要があり、
        それは文字起こしの worker（#25）の仕事になる。
    """
    # mp3: ID3 タグから始まるか、フレームの同期語（0xFF 0xE0 以上）から始まる
    if data.startswith(b"ID3"):
        return "audio/mpeg"
    if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        return "audio/mpeg"

    # WAV: RIFF....WAVE（4〜7 バイト目は長さなので読み飛ばす）
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "audio/wav"

    # m4a・mp4: 「箱（box）」を並べた形式で、最初の箱が ftyp（ファイルの種類）。
    #   0〜3 バイト目: 箱の長さ、4〜7 バイト目: "ftyp"、8〜11 バイト目: ブランド
    if data[4:8] == b"ftyp" and data[8:12] in _ISO_AUDIO_BRANDS:
        return "audio/mp4"

    return None


def conversation_audio_key(conversation_id: int) -> str:
    """録音のストレージ上のキー（AUD-02）。

    会話記録ごとに 1 つに決めて、録り直しでは同じキーに上書きする。
    アップロードのたびに新しいキーにすると、古い録音を消し損ねたときに
    誰にも参照されない音声（第三者の声を含む個人情報）が残るため
    （名刺画像と同じ考え方。docs/11-card-image.md §6）。
    """
    return f"conversations/{conversation_id}/audio"


def conversation_recording_key(conversation_id: int, position: int) -> str:
    """複数録音のうち 1 本のキー（#69。REC-11）。

    位置ごとに決めて、同じ位置への送り直しでは同じキーに上書きする。
    アップロードのたびに新しいキーにすると、古い音声（第三者の声を含む個人情報）が
    誰にも参照されないまま残る（conversation_audio_key と同じ考え方）。

    単一の録音（conversations/{id}/audio）と場所を分けている理由:
        旧方式の録音を上書きしないため。会話は片方の方式しか使わない（REC-13）が、
        同じキーにすると移行のときに取り違える。
    """
    return f"conversations/{conversation_id}/recordings/{position}"
