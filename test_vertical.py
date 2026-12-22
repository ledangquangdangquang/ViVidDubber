"""Self-check: the vertical 9:16 burn with title bands (burn_subtitles(vertical=True)). Run: python test_vertical.py"""
import subprocess
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

import app
from pipeline.media import burn_subtitles, probe_media

SRT = "1\n00:00:00,500 --> 00:00:02,500\nÔng nội mình chỉ cách thắt nút\n"


def _video_size(path: Path) -> tuple[int, int]:
    video = next(s for s in probe_media(path)["streams"] if s["codec_type"] == "video")
    return video["width"], video["height"]


def _source(path: Path, size: str) -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=d=3:s={size}:r=10", "-f", "lavfi",
                    "-i", "sine=d=3", "-pix_fmt", "yuv420p", "-shortest", str(path)], check=True, stdin=subprocess.DEVNULL)
    return path


def test_vertical_burn():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        srt = root / "vi.srt"
        srt.write_text(SRT, encoding="utf-8")
        # Wide and portrait sources, whole (blurred fill) or cropped, all end up 1080x1920;
        # ":" and "%" in a title must not break drawtext.
        for size in ("640x360", "360x640"):
            src = _source(root / f"in_{size}.mp4", size)
            for crop in (False, True):
                out = burn_subtitles(src, srt, root / f"out_{size}_{crop}.mp4", vertical=True, vertical_crop=crop,
                                     title_top="ÔNG NỘI DẠY: 100% CHẮC", title_bottom="Nút dây ít ai biết", credit="Cre: kênh")
                assert _video_size(out) == (1080, 1920), (size, crop, _video_size(out))
                assert any(s["codec_type"] == "audio" for s in probe_media(out)["streams"])
        # Fit mode with no subs, credit or titles: the picture chain ends right at the overlay label.
        bare = burn_subtitles(root / "in_640x360.mp4", None, root / "bare.mp4", vertical=True)
        assert _video_size(bare) == (1080, 1920)
        # Off = the source framing, as before.
        plain = burn_subtitles(root / "in_640x360.mp4", srt, root / "plain.mp4")
        assert _video_size(plain) == (640, 360)


def test_title_length_checked():
    # No `with TestClient`: lifespan would start the queue worker. The 400 comes before any job is created.
    response = TestClient(app.app, base_url="http://localhost").post("/api/jobs", data={"video_url": "https://www.youtube.com/watch?v=x", "title_top": "x" * 41})
    assert response.status_code == 400 and "40" in response.json()["detail"], response.text
    assert app._vertical_args({"vertical": "false", "title_top": "a"}) == {}
    assert app._vertical_args({"vertical": "true", "title_top": "a"}) == {
        "vertical": True, "vertical_crop": False, "title_top": "a", "title_bottom": ""}
    assert app._vertical_args({"vertical": "true", "vertical_layout": "crop"})["vertical_crop"] is True


if __name__ == "__main__":
    test_vertical_burn()
    test_title_length_checked()
    print("ok")
