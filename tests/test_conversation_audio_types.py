"""録音の種類の判定と、ストレージのキーのテスト（app/core/conversation_audio.py）。

仕様書 docs/specs/conversation-audio.md の AUD-02・AUD-09 に対応する。

このファイルがストレージに繋がない理由:
    detect_audio_type と conversation_audio_key は純粋な計算なので、
    DB もストレージも要らない。文字起こしの worker（#25）からも
    同じ関数を使うため、FastAPI にもストレージにも依存させていない。

テストの音声について:
    実際の会話の録音はリポジトリに入れない（第三者の声を含む個人情報のため）。
    判定は先頭のバイト列だけを見るので、「正しい先頭 + ダミーのバイト列」を
    テストの中で作る（AGENTS.md の「テストにはダミーのデータを使う」）。
"""

import pytest

from app.core.conversation_audio import (
    MAX_AUDIO_BYTES,
    conversation_audio_key,
    detect_audio_type,
)

# 先頭のバイト列だけが本物で、後ろはダミー
M4A = b"\x00\x00\x00\x20ftypM4A " + b"\x00\x00\x00\x00M4A mp42isom" + b"dummy-m4a-body"
MP4_GENERIC = b"\x00\x00\x00\x20ftypmp42" + b"\x00\x00\x00\x00mp42isom" + b"dummy-mp4-body"
MP3_ID3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"dummy-mp3-body"
MP3_FRAME = b"\xff\xfb\x90\x00" + b"dummy-mp3-body"
WAV = b"RIFF" + b"\x24\x00\x00\x00" + b"WAVE" + b"dummy-wav-body"


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (M4A, "audio/mp4"),
        (MP4_GENERIC, "audio/mp4"),
        (MP3_ID3, "audio/mpeg"),
        (MP3_FRAME, "audio/mpeg"),
        (WAV, "audio/wav"),
    ],
    ids=["m4a", "mp4-generic-brand", "mp3-id3", "mp3-frame-sync", "wav"],
)
def test_detects_supported_audio(data: bytes, expected: str) -> None:
    """受け付ける形式の Content-Type を返すこと（AUD-09）。

    expo-audio が出力するのは m4a。端末や版によって ftyp のブランドが
    M4A ではなく mp42・isom になることがあるため、どちらも受け付ける。
    """
    assert detect_audio_type(data) == expected


@pytest.mark.parametrize(
    "data",
    [
        b"\xff\xd8\xff\xe0dummy-jpeg",  # JPEG（名刺画像の方で受け付けるもの）
        b"\x89PNG\r\n\x1a\ndummy-png",
        b"%PDF-1.7\ndummy-pdf",
        b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic",  # HEIC（画像）
        b"\x00\x00\x00\x18ftypqt  \x00\x00\x00\x00qt  ",  # QuickTime（対象外の入れ物）
        b"plain text",
        b"",
        b"\xff",  # 1 バイトだけ（mp3 の同期語の判定で範囲外を読まないこと）
    ],
    ids=["jpeg", "png", "pdf", "heic", "quicktime", "text", "empty", "single-byte"],
)
def test_rejects_other_formats(data: bytes) -> None:
    """受け付けない形式では None を返すこと。

    空や 1 バイトだけのバイト列でも例外にならないこと（範囲外を読まない）も
    ここで確かめている。
    """
    assert detect_audio_type(data) is None


def test_key_is_one_per_conversation() -> None:
    """キーは会話記録ごとに 1 つに決まること（AUD-02）。

    録り直しで同じキーに上書きするため、呼ぶたびに変わってはいけない。
    変わると、古い録音（第三者の声）が消し損ねで残る。
    """
    assert conversation_audio_key(42) == "conversations/42/audio"
    assert conversation_audio_key(42) == conversation_audio_key(42)
    assert conversation_audio_key(42) != conversation_audio_key(43)


def test_max_audio_bytes_is_50mb() -> None:
    """上限が 50 MB であること（AUD-07）。

    仕様書に書いた値と実装がずれると、エラーメッセージの「上限 50 MB」が
    嘘になる。
    """
    assert MAX_AUDIO_BYTES == 50 * 1024 * 1024
