"""Self-check: the drag-positions editor (app.get_layout / save_layout) and the positions in the burn.
Run: python test_layout.py"""
import subprocess
import tempfile
from pathlib import Path

import app
from pipeline.media import burn_subtitles
from pipeline.title_bar import CARD_H, TOP
from test_subtitle_edit import _job, _status_code

W, H = 1280, 720


def _video(path: Path, color="white") -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color={color}:d=2:s={W}x{H}:r=10", "-f", "lavfi",
                    "-i", "sine=d=2", "-pix_fmt", "yuv420p", "-shortest", str(path)], check=True, stdin=subprocess.DEVNULL)
    return path


def _gray(path: Path) -> bytes:
    return subprocess.run(["ffmpeg", "-v", "error", "-ss", "1", "-i", str(path), "-frames:v", "1", "-f", "rawvideo",
                           "-pix_fmt", "gray", "-"], check=True, capture_output=True).stdout[: W * H]


def _rows(px: bytes, test) -> list[int]:
    return [y for y in range(H) if any(test(v) for v in px[y * W:(y + 1) * W])]


def test_api():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        app._JOBS_FILE = root / "jobs.json"
        job_dir = _job(root, "lay", "done", export_mode="burn", title_bar="true", title_vi="Tiêu đề",
                       show_source="true", source_credit="Kênh", subtitle_font_size="22")
        _video(job_dir / "input.mp4")
        (job_dir / "out.mp4").write_bytes(b"x")
        app.JOBS["lay"].files["output_burned_video"] = str(job_dir / "out.mp4")
        got = app.get_layout("lay")
        assert (got["width"], got["height"]) == (W, H) and (job_dir / "layout_frame.jpg").is_file()
        assert got["title"]["pos"] is None and got["credit"]["below_title"] and got["sub"]["text"] == "Xin chào"
        x0, y0, x1, y1 = got["title"]["box"]
        assert 0 < x0 < 0.5 < x1 < 1 and abs(y0 - TOP / 1080) < 0.01 and abs(y1 - (TOP + CARD_H) / 1080) < 0.01
        assert _status_code(app.save_layout, "lay", title=[0.5, 1.2], credit=None, sub=None) == 400
        assert _status_code(app.save_layout, "lay", title=None, credit=[0.1], sub=None) == 400
        assert app.save_layout("lay", title=[0.4, 0.5], credit=[0.1, 0.2], sub=0.2)["status"] == "queued"
        job = app.JOBS["lay"]
        assert (job.options["layout_title"], job.options["layout_credit"], job.options["layout_sub"]) == ("0.4000,0.5000", "0.1000,0.2000", "0.2000")
        assert not (job_dir / "out.mp4").exists() and job.options["redub"] == "true"  # a done job renders again
        assert app._layout_args(job.options) == {"title_xy": (0.4, 0.5), "credit_xy": (0.1, 0.2), "sub_margin": 0.2}
        job.status = "paused"
        assert _status_code(app.save_layout, "lay", title=None, credit=None, sub=None, texts=[{"text": "", "x": 0, "y": 0}]) == 400
        assert _status_code(app.save_layout, "lay", title=None, credit=None, sub=None, texts=[{"text": "a", "x": 0, "y": 0}] * 6) == 400
        app.save_layout("lay", title=None, credit=None, sub=None, texts=[{"text": " Theo dõi  page ", "x": 0.1, "y": 0.8}])
        assert app._layout_args(job.options) == {"texts": [{"text": "Theo dõi page", "x": 0.1, "y": 0.8}]}
        assert app.get_layout("lay")["texts"] == [{"text": "Theo dõi page", "x": 0.1, "y": 0.8}]
        job.status = "queued"
        assert _status_code(app.save_layout, "lay", title=None, credit=None, sub=None) == 409  # queued now
        job.status = "paused"
        app.save_layout("lay", title=None, credit=None, sub=None)  # null = back to the default place
        assert not any(k.startswith("layout_") for k in job.options) and job.status == "paused"
        assert app._layout_args(job.options) == {}
        app.QUEUE_PENDING.clear()


def test_burn_positions():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        src, srt = _video(root / "in.mp4", "black"), root / "s.srt"
        srt.write_text("1\n00:00:00,000 --> 00:00:05,000\nXin chào\n", encoding="utf-8")
        plain, moved = root / "plain.mp4", root / "moved.mp4"
        burn_subtitles(src, srt, plain, title_bar="Tiêu đề")
        burn_subtitles(src, srt, moved, title_bar="Tiêu đề", title_xy=(0.5, 0.2), sub_margin=0.5)
        card = lambda v: 20 < v < 120  # the card's ~60% fill over black lifts it a little; text is near white
        a, b = _gray(plain), _gray(moved)
        assert min(_rows(a, card)) < H * 0.1 and min(_rows(b, card)) > H * 0.18, "card did not move down"
        assert not [y for y in _rows(b, lambda v: v > 200) if y > H * 0.9], "subtitles still at the bottom"
        sub_a = [y for y in _rows(a, lambda v: v > 200) if y > H * 0.5]
        sub_b = [y for y in _rows(b, lambda v: v > 200) if H * 0.4 < y < H * 0.52]  # MarginV 144/288: bottom at mid-height
        assert sub_a and max(sub_a) > H * 0.9, "default subtitles sit near the bottom"
        assert sub_b, "subtitles did not move up to the middle"
        free = root / "free.mp4"
        burn_subtitles(src, None, free, texts=[{"text": "Theo dõi: 100%", "x": 0.1, "y": 0.7}])
        rows = _rows(_gray(free), lambda v: v > 200)
        assert rows and H * 0.69 < min(rows) < H * 0.73 and max(rows) < H * 0.76, (rows[:2], rows[-2:])
        cred = root / "cred.mp4"
        burn_subtitles(src, None, cred, credit="Cre: X", credit_xy=(0.5, 0.5))
        rows = _rows(_gray(cred), lambda v: v > 200)
        assert rows and H * 0.49 < min(rows) < H * 0.53, rows[:3]



def test_add_form_fields():
    """Positions dragged on the black stage come in as form fields: "x,y" / "m", "" = default."""
    from fastapi.testclient import TestClient
    assert (app._form_fractions("", 2), app._form_fractions("0.5,0.02", 2), app._form_fractions("0.1", 1)) == ("", "0.5000,0.0200", "0.1000")
    # No `with TestClient`: lifespan would start the queue worker. The 400 comes before any job is created.
    for field, bad in (("layout_title", "0.5,1.5"), ("layout_credit", "x,y"), ("layout_sub", "0.1,0.2"),
                       ("layout_texts", "not json"), ("layout_texts", '[{"text": "", "x": 0, "y": 0}]')):
        r = TestClient(app.app, base_url="http://localhost").post("/api/jobs", data={"video_url": "https://www.youtube.com/watch?v=x", field: bad})
        assert r.status_code == 400, (field, r.status_code)

if __name__ == "__main__":
    test_api()
    test_burn_positions()
    test_add_form_fields()
    print("ok")
