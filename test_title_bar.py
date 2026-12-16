"""Self-check: the film-strip title bar on a landscape burn (burn_subtitles(title_bar=...), app._title_bar_args).
Run: python test_title_bar.py"""
import subprocess
import tempfile
from pathlib import Path

import app
from pipeline.media import burn_subtitles, probe_media
from pipeline.title_bar import STRIP, TEXT_Y, bar_height


def _frame_rows(path: Path, w: int, h: int) -> bytes:
    """One grey frame at 1 s, raw bytes, row-major."""
    return subprocess.run(["ffmpeg", "-v", "error", "-ss", "1", "-i", str(path), "-frames:v", "1", "-f", "rawvideo",
                           "-pix_fmt", "gray", "-"], check=True, capture_output=True).stdout[: w * h]


def test_burn():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        src, out = root / "in.mp4", root / "out.mp4"
        # white picture: dark strip on top, light title text in it, fading out to the untouched picture below
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=white:d=2:s=1280x720:r=10", "-f", "lavfi",
                        "-i", "sine=d=2", "-pix_fmt", "yuv420p", "-shortest", str(src)], check=True, stdin=subprocess.DEVNULL)
        burn_subtitles(src, None, out, title_bar="Tiêu đề: 100% \"thật\"")
        video = next(s for s in probe_media(out)["streams"] if s["codec_type"] == "video")
        assert (video["width"], video["height"]) == (1280, 720)
        assert any(s["codec_type"] == "audio" for s in probe_media(out)["streams"])
        px = _frame_rows(out, 1280, 720)
        k = 720 / 1080
        strip = px[int(14 * k) * 1280 + 5]  # left end of the strip, under the sprockets: no text there
        below = px[(bar_height(720) + 3) * 1280 + 640]
        assert strip < 90 and below > 240, (strip, below)
        text_row = px[int(TEXT_Y * k) * 1280: int(TEXT_Y * k) * 1280 + 1280]
        assert any(v > 180 for v in text_row[400:880]), "no light title text in the strip"
        assert STRIP < bar_height(1080)  # the fade runs past the opaque strip


class _Fake:
    def __init__(self, fail=False):
        self.fail = fail

    def translate_blocks(self, blocks, source_lang="en", target_lang="vi"):
        if self.fail:
            raise RuntimeError("offline")
        return [app.SubtitleBlock(b.index, b.start, b.end, "Tiêu đề đã dịch") for b in blocks]


def test_args():
    app._save_jobs = lambda: None  # don't touch the real jobs/jobs.json
    app.JOBS["t"] = app.JobState(id="t")
    base = {"title_bar": "true", "export_mode": "burn", "original_stem": "My video title"}
    calls = []
    app._make_translator = lambda opts: (calls.append(1), _Fake())[1]
    opts = dict(base)
    assert app._title_bar_args("t", opts) == {"title_bar": "Tiêu đề đã dịch"}
    assert app._title_bar_args("t", opts) == {"title_bar": "Tiêu đề đã dịch"} and len(calls) == 1  # translated once
    app._make_translator = lambda opts: _Fake(fail=True)
    assert app._title_bar_args("t", dict(base)) == {"title_bar": "My video title"}  # failure keeps the original
    for off in ({"title_bar": "false"}, {"vertical": "true"}, {"export_mode": "soft"}):
        assert app._title_bar_args("t", {**base, **off}) == {}


def test_editor():
    """The subtitle editor reads and overwrites the bar's title; empty = translate it again."""
    import test_subtitle_edit as tse
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        app._JOBS_FILE = root / "jobs.json"
        tse._job(root, "plain", "done")
        assert app.get_subtitles("plain")["title"] is None  # no bar: the editor hides the field
        tse._job(root, "bar", "paused", title_bar="true", export_mode="burn", original_stem="My video", title_vi="Video của tôi")
        got = app.get_subtitles("bar")
        assert (got["title"], got["title_source"]) == ("Video của tôi", "My video")
        assert tse._status_code(app.save_subtitles, "bar", texts=["a", "b"], title="x" * 151) == 400
        app.save_subtitles("bar", texts=["Xin chào", "Tạm biệt"], title="  Video  hay \n")
        assert app.JOBS["bar"].options["title_vi"] == "Video hay"
        app.JOBS["bar"].status = "done"
        app.save_subtitles("bar", texts=["Xin chào", "Tạm biệt"], title="")
        assert "title_vi" not in app.JOBS["bar"].options
        app.QUEUE_PENDING.clear()


if __name__ == "__main__":
    test_burn()
    test_args()
    test_editor()
    print("ok")
