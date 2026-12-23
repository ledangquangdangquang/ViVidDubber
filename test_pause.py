"""Self-check: pause / resume are visible at once and do what they say.
Run: python test_pause.py"""
import tempfile
from pathlib import Path

import app
from test_subtitle_edit import _job


def test_pause_resume():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        app._JOBS_FILE = root / "jobs.json"
        _job(root, "run", "running")
        _job(root, "wait", "queued")
        _job(root, "other", "queued")
        app.QUEUE_PENDING[:] = ["wait", "other"]
        app.QUEUE_RUNNING = "run"

        # a waiting job pauses at once and leaves the queue
        assert app.pause_job("wait")["status"] == "paused" and app.QUEUE_PENDING == ["other"]

        # a running job: the API says "pausing" right away (pause_requested), the worker stops at the next step
        app.pause_job("run")
        payload = app.get_job("run")
        assert payload["status"] == "running" and payload["pause_requested"]
        # [resume] before the stop drops the pause; nothing is queued twice
        assert app.resume_job("run")["status"] == "running" and not app.get_job("run")["pause_requested"]
        assert app.QUEUE_PENDING == ["other"]

        # the worker reaches a step boundary: paused even if that step's output exists (a resumed job skips steps)
        app.pause_job("run")
        done = root / "run" / "audio.wav"
        done.write_bytes(b"x")
        assert app._begin_step("run", "Extracting audio", 10, done) == "pause"
        assert app.get_job("run")["status"] == "paused" and app.get_job("run")["step"] == "Extracting audio"
        app.QUEUE_RUNNING = None

        # [resume] on a paused job: next to run (front), and a double click doesn't queue it twice
        assert app.resume_job("wait")["status"] == "queued"
        app.resume_job("wait")
        assert app.QUEUE_PENDING == ["wait", "other"]
        app.resume_job("run")
        assert app.QUEUE_PENDING == ["run", "wait", "other"]
        assert app._begin_step("run", "Extracting audio", 10, done) is False  # not paused any more: skips as before
        app.QUEUE_PENDING.clear()

        # a pause that lands as the job finishes leaves it finished
        app.JOBS["other"].status = "done"
        assert app.pause_job("other")["status"] == "done" and app.JOBS["other"].status == "done"
        # one that lands while the worker is picking the job up (off the queue, not running yet) is kept
        app.JOBS["wait"].status = "queued"
        app.pause_job("wait")
        assert app.JOBS["wait"].pause_requested


if __name__ == "__main__":
    test_pause_resume()
    print("ok")
