"""
Tiny helpers that generate real, taggable audio/test images for the tests.
"""

import io
import struct
import wave
from pathlib import Path


def write_silent_wav(path: Path, seconds: float = 1.0, rate: int = 8000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x00\x00" * int(rate * seconds))
    return path


def write_mp3_with_id3(
    path: Path,
    title: str,
    artist: str,
    album: str = "Album",
    cover: bytes | None = None,
    extra_frames: bytes = b"",
) -> Path:
    """
    Writes a file recognised as MP3 by its ID3 header (TinyTag reads the ID3
    tags; the audio payload is irrelevant for indexing tests).
    """
    from mutagen.id3 import APIC, TALB, TIT2, TPE1, ID3

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(extra_frames or b"\xff\xfb\x90\x00" * 64)
    tags = ID3()
    tags.add(TIT2(encoding=3, text=[title]))
    tags.add(TPE1(encoding=3, text=[artist]))
    tags.add(TALB(encoding=3, text=[album]))
    if cover:
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover))
    tags.save(str(path))
    return path


def png_bytes(color=(200, 40, 40), size=(300, 300)) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


def jpeg_bytes(color=(200, 40, 40), size=(300, 200)) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "JPEG")
    return buffer.getvalue()


def wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as wav:
        frames = wav.getnframes()
        rate = wav.getframerate()
    return frames / float(rate) if rate else 0.0


_ = struct  # keep import for future helpers
