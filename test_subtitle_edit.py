"""Self-check: subtitle review stop + edit/re-render API. Run: python test_subtitle_edit.py"""
import tempfile
import threading
import time
from pathlib import Path

from fastapi import HTTPException

import app

VI = "1\n00:00:01,000 --> 00:00:02,000\nXin chào\n\n2\n00:00:03,000 --> 00:00:04,500\nTạm biệt\n"
EN = "1\n00:00:01,000 --> 00:00:02,000\nHello\n\n2\n00:00:03,000 --> 00:00:04,500\nGoodbye\n"


def _job(root: Path, job_id: str, status: str, **options) -> Path:
    job_dir = root / job_id
    job_dir.mkdir()
    (job_dir / "vi.srt").write_text(VI, encoding="utf-8")
    (job_dir / "original.srt").write_text(EN, encoding="utf-8")
    files = {"input": str(job_dir / "input.mp4"), "vi_srt": str(job_dir / "vi.srt"), "original_srt": str(job_dir / "original.srt")}
    app.JOBS[job_id] = app.JobState(id=job_id, status=status, files=files, options=dict(options))
    return job_dir


def _status_code(fn, *args, **kw) -> int:
    try:
        fn(*args, **kw)
    except HTTPException as exc:
        return exc.status_code
    raise AssertionError("expected HTTPException")


def test_review_edit_and_rerender():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        app._JOBS_FILE = root / "jobs.json"

        _job(root, "rev", "paused", review_pending="true")
        assert app.get_subtitles("rev")["blocks"] == [
            {"start": "00:00:01,000", "end": "00:00:02,000", "text": "Xin chào", "source": "Hello"},
            {"start": "00:00:03,000", "end": "00:00:04,500", "text": "Tạm biệt", "source": "Goodbye"},
        ]
        assert _status_code(app.save_subtitles, "rev", texts=["một"]) == 400  # line count must match
        assert _status_code(app.save_subtitles, "rev", texts=["một", "  "]) == 400  # empty cue
        app.save_subtitles("rev", texts=["Chào  bạn\n\nnhé", "Tạm biệt"])
        job = app.JOBS["rev"]
        assert (job.status, job.options) == ("queued", {"reviewed": "true"})
        assert "Chào bạn nhé" in (root / "rev" / "vi.srt").read_text(encoding="utf-8")
        assert "00:00:03,000 --> 00:00:04,500" in (root / "rev" / "vi.srt").read_text(encoding="utf-8")
        assert app.QUEUE_PENDING == ["rev"]
        assert _status_code(app.save_subtitles, "rev", texts=["a", "b"]) == 409  # queued: no edits under the worker

        done_dir = _job(root, "done", "done", reviewed="true")
        for name in ("input_vi_soft.mp4", "input_vi_dub.mp4", "input_vi_burned.mp4", "burned_video_only.mp4", "background.wav"):
            (done_dir / name).write_bytes(b"x")
        app.JOBS["done"].files.update(output_video=str(done_dir / "input_vi_soft.mp4"),
                                      output_dubbed_video=str(done_dir / "input_vi_dub.mp4"),
                                      output_burned_video=str(done_dir / "input_vi_burned.mp4"))
        app.save_subtitles("done", texts=["Xin chào", "Hẹn gặp lại"])
        assert sorted(p.name for p in done_dir.iterdir()) == ["background.wav", "original.srt", "vi.srt"]  # earlier steps stay
        assert set(app.JOBS["done"].files) == {"input", "vi_srt", "original_srt"}
        assert app.JOBS["done"].options["redub"] == "true" and app.JOBS["done"].status == "queued"

        _job(root, "later", "paused", review_pending="true")
        app.resume_job("later")  # [resume] keeps the translation as is
        assert app.JOBS["later"].options == {"reviewed": "true"} and app.JOBS["later"].status == "queued"

        _job(root, "nosrt", "done")
        (root / "nosrt" / "vi.srt").unlink()
        assert _status_code(app.get_subtitles, "nosrt") == 404
    app.JOBS.clear()
    app.QUEUE_PENDING.clear()


def test_edit_while_paused_replaces_the_picture():
    """The picture is burned in the background during the dub: edited while paused, it must not keep the old lines."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        app._JOBS_FILE, app._DONE_VIDEOS_FILE, app._STATS_FILE = root / "jobs.json", root / "done.txt", root / "stats.json"
        job_dir = _job(root, "p", "paused", export_mode="burn", dub="true", tts_provider="edge", target_lang="vi")
        (job_dir / "input.mp4").write_bytes(b"x")
        picture = job_dir / "burned_video_only.mp4"

        def old_burn():
            time.sleep(0.5)  # still encoding when the edit is saved
            picture.write_bytes(b"old lines")

        app._BURNS["p"] = threading.Thread(target=old_burn)
        app._BURNS["p"].start()
        app.save_subtitles("p", texts=["Dòng mới", "Tạm biệt"])
        names = ("burn_subtitles", "mux_soft_subtitles", "create_vietnamese_dub", "replace_audio")
        real = {name: getattr(app, name) for name in names}
        app.burn_subtitles = lambda _video, srt, out, **kw: out.write_text(srt.read_text(encoding="utf-8"), encoding="utf-8")
        app.mux_soft_subtitles = lambda _video, _srt, out: out.write_bytes(b"soft")
        app.create_vietnamese_dub = lambda _video, _blocks, _dir, out, **kw: out.write_bytes(b"dub")
        app.replace_audio = lambda video, _audio, out: out.write_bytes(video.read_bytes())
        try:
            app._run_job("p")
        finally:
            for name, fn in real.items():
                setattr(app, name, fn)
        assert app.JOBS["p"].status == "done", app.JOBS["p"].error
        assert "Dòng mới" in (job_dir / "output_vi_burned.mp4").read_text(encoding="utf-8")

        layout_dir = _job(root, "e", "error", export_mode="burn")
        (layout_dir / "burned_video_only.mp4").write_bytes(b"old places")
        app.save_layout("e", title=[0.5, 0.5], credit=None, sub=None, texts=None)
        assert not (layout_dir / "burned_video_only.mp4").exists() and app.JOBS["e"].status == "error"
    app.JOBS.clear()
    app.QUEUE_PENDING.clear()


if __name__ == "__main__":
    test_edit_while_paused_replaces_the_picture()
    test_review_edit_and_rerender()
    print("ok")
