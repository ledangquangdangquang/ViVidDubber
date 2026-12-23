"""Self-check: odd input files and folders (real ffmpeg). Run: python test_media.py"""
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf

from pipeline.media import burn_subtitles, extract_audio, fits_mp4
from pipeline.subtitle import parse_srt
from pipeline.tts import _mux_dub_audio

SRT = "1\n00:00:00,500 --> 00:00:02,000\nXin chào\n"


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True, stdin=subprocess.DEVNULL)


def _sound_starts(path: Path) -> float:
    data, rate = sf.read(str(path), always_2d=True)
    return float(np.argmax(np.abs(data[:, 0]) > 0.02)) / rate


def test_late_sound_keeps_its_time():
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=10:d=6", "-itsoffset", "2", "-f", "lavfi", "-i", "sine=d=4",
                "-c:v", "libx264", "-c:a", "aac", str(d / "late.mkv"))
        extract_audio(d / "late.mkv", d / "a.wav")
        assert abs(_sound_starts(d / "a.wav") - 2) < 0.1, _sound_starts(d / "a.wav")
        # the voice must not wait for the original track either
        _ffmpeg("-f", "lavfi", "-i", "sine=f=300:d=6", str(d / "voice.wav"))
        _mux_dub_audio(d / "late.mkv", d / "voice.wav", d / "dub.mp4", 1.0, 0.1)
        extract_audio(d / "dub.mp4", d / "dub.wav")
        assert _sound_starts(d / "dub.wav") < 0.1, _sound_starts(d / "dub.wav")


def test_quote_in_the_folder_name():
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "Quang's videos: 1, [a]"
        d.mkdir()
        _ffmpeg("-f", "lavfi", "-i", "color=s=320x240:r=10:d=1", "-c:v", "libx264", str(d / "in.mp4"))
        (d / "s.srt").write_text(SRT, encoding="utf-8")
        burn_subtitles(d / "in.mp4", d / "s.srt", d / "out.mp4", credit="Cre: it's", title_bar="Tiêu đề",
                       texts=[{"text": "hi", "x": 0.1, "y": 0.1}])
        assert (d / "out.mp4").stat().st_size > 0


def test_vp8_is_refused():
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        for codec, ok in (("libvpx", False), ("libvpx-vp9", True)):
            video = d / f"{codec}.webm"
            _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=10:d=1", "-c:v", codec, str(video))
            assert fits_mp4(video) is ok, codec
        assert not (d / "mp4_check.mp4").exists()


def test_loose_srt_times():
    for times in ("0:00:01,000 --> 0:00:03,500", "00:00:01 000 --> 00:00:03 500", "00:00:01.000 --> 00:00:03.500"):
        (block,) = parse_srt(f"1\n{times}\nhi\n")
        assert (block.start, block.end) == ("00:00:01,000", "00:00:03,500"), times


if __name__ == "__main__":
    test_late_sound_keeps_its_time()
    test_quote_in_the_folder_name()
    test_vp8_is_refused()
    test_loose_srt_times()
    print("ok")
