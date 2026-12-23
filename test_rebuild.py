"""Self-check: rebuild a finished job and open its folder (app.rebuild_job, app.open_job_folder). Run: python test_rebuild.py"""
import tempfile
from pathlib import Path
from unittest import mock

import app
from test_subtitle_edit import _job, _status_code


def test_rebuild():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        app._JOBS_FILE = root / "jobs.json"
        job_dir = _job(root, "rb", "done", cut_start="1", cut_end="2", title_vi="Tiêu đề")
        for name in ("out_soft.mp4", "out_burned.mp4", "burned_video_only.mp4"):
            (job_dir / name).write_bytes(b"x")
        app.JOBS["rb"].files.update(output_video=str(job_dir / "out_soft.mp4"), output_burned_video=str(job_dir / "out_burned.mp4"))
        app.rebuild_job("rb")
        job = app.JOBS["rb"]
        assert sorted(p.name for p in job_dir.iterdir()) == ["original.srt", "vi.srt"]  # earlier steps stay
        assert job.status == "queued" and job.options == {"title_vi": "Tiêu đề", "redub": "true", "picture_stale": "true"}
        assert _status_code(app.rebuild_job, "rb") == 409  # only a done job
        assert _status_code(app.rebuild_job, "nope") == 404
        app.QUEUE_PENDING.clear()


def test_open():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        job_dir = _job(root, "op", "done")
        (job_dir / "out.mp4").write_bytes(b"x")
        app.JOBS["op"].files["output_burned_video"] = str(job_dir / "out.mp4")
        with mock.patch.object(app.subprocess, "Popen") as popen, mock.patch.object(app.subprocess, "run") as run, \
                mock.patch.object(app.sys, "platform", "linux"):
            run.return_value.returncode = 1  # no FileManager1 on D-Bus: fall back to xdg-open on the folder
            assert app.open_job_folder("op")["path"] == str(job_dir / "out.mp4")
            cmd = " ".join(run.call_args[0][0])
            assert "ShowItems" in cmd and (job_dir / "out.mp4").resolve().as_uri() in cmd
            popen.assert_called_once_with(["xdg-open", str(job_dir)])
            run.return_value.returncode = 0
            popen.reset_mock()
            app.open_job_folder("op")
            popen.assert_not_called()


if __name__ == "__main__":
    test_rebuild()
    test_open()
    print("ok")
