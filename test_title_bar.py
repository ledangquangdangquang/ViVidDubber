"""Self-check: the title card on a landscape burn (burn_subtitles(title_bar=...), app._title_bar_args).
Run: python test_title_bar.py"""
import subprocess
import tempfile
from pathlib import Path

import app
from pipeline.media import burn_subtitles, probe_media
from pipeline.title_bar import CARD_H, TOP, bar_height


def _frame_rows(path: Path, w: int, h: int) -> bytes:
    """One grey frame at 1 s, raw bytes, row-major."""
    return subprocess.run(["ffmpeg", "-v", "error", "-ss", "1", "-i", str(path), "-frames:v", "1", "-f", "rawvideo",
                           "-pix_fmt", "gray", "-"], check=True, capture_output=True).stdout[: w * h]


def test_burn():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        src, out = root / "in.mp4", root / "out.mp4"
        # white picture: a dark translucent card floats at the top centre with white text, the rest stays white
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=white:d=2:s=1280x720:r=10", "-f", "lavfi",
                        "-i", "sine=d=2", "-pix_fmt", "yuv420p", "-shortest", str(src)], check=True, stdin=subprocess.DEVNULL)
        burn_subtitles(src, None, out, title_bar="Tiêu đề: 100% \"thật\"")
        video = next(s for s in probe_media(out)["streams"] if s["codec_type"] == "video")
        assert (video["width"], video["height"]) == (1280, 720)
        assert any(s["codec_type"] == "audio" for s in probe_media(out)["streams"])
        px = _frame_rows(out, 1280, 720)
        k = 720 / 1080
        row = px[int((TOP + CARD_H / 2) * k) * 1280: int((TOP + CARD_H / 2) * k) * 1280 + 1280]
        assert px[2 * 1280 + 5] > 240, "the card must float, not span the top edge"
        assert any(80 < v < 150 for v in row), "no translucent dark card"  # ~60% dark over white
        assert any(v > 230 for v in row[500:780]), "no white title text on the card"
        assert px[(bar_height(720) + 3) * 1280 + 640] > 240  # below card + shadow: picture untouched



def test_credit_below_card():
    from pipeline.media import _credit_filter
    from pipeline.title_bar import CARD_BOTTOM
    f = Path("c.txt")
    assert "y=h*0.0350" in _credit_filter(f, "tl", "outline", "sans", 1.0)  # no card: the usual corner
    assert f"y=h*{CARD_BOTTOM + 0.015:.4f}" in _credit_filter(f, "tr", "outline", "sans", 1.0, CARD_BOTTOM + 0.015)
    assert "y=h-th-h*0.035" in _credit_filter(f, "bl", "outline", "sans", 1.0, 0.5)  # bottom corners never move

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
    test_credit_below_card()
    test_args()
    test_editor()
    print("ok")
