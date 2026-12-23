"""Self-check: "→ Downloads all" copies each finished job's final video once, into
~/Downloads/ViVidDubber-<today>/. Run: python test_export.py"""
import os
import tempfile
import time
from pathlib import Path

from fastapi.testclient import TestClient

import app


def _export() -> dict:
    """Start the background copy and poll it the way the UI does."""
    state = app.export_done()
    while state["running"]:
        time.sleep(0.05)
        state = app.export_status()
    return state


def test_export_done():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        os.environ["HOME"] = str(root)  # Path.home() -> the temp dir, so ~/Downloads is ours
        for name in ("burned", "dub"):
            (root / name).mkdir()
        (root / "burned" / "output_vi_burned.mp4").write_bytes(b"burned")
        (root / "burned" / "output_vi_dub.mp4").write_bytes(b"dub-too")
        (root / "dub" / "output_vi_dub.mp4").write_bytes(b"dub")
        burned = {"output_burned_video": str(root / "burned" / "output_vi_burned.mp4"),
                  "output_dubbed_video": str(root / "burned" / "output_vi_dub.mp4")}
        app.JOBS.clear()
        app.JOBS.update({
            "burned": app.JobState(id="burned", status="done", files=burned, options={"original_stem": "A"}),
            "dub": app.JobState(id="dub", status="done", files={"output_dubbed_video": str(root / "dub" / "output_vi_dub.mp4")},
                                options={"original_stem": "B"}),
            "pending": app.JobState(id="pending", status="queued", files=burned),
        })

        # An earlier day already holds B: it is skipped, not copied into today's folder again.
        earlier = root / "Downloads" / "ViVidDubber-2000-01-01"
        earlier.mkdir(parents=True)
        (earlier / "B_vi_dub.mp4").write_bytes(b"dub")

        result = _export()
        assert (result["done"], result["total"], result["copied"], result["skipped"]) == (2, 2, 1, 1), result
        today = root / "Downloads" / f"ViVidDubber-{time.strftime('%Y-%m-%d')}"
        assert {p.name: p.read_bytes() for p in today.iterdir()} == {"A_vi_burned.mp4": b"burned"}  # burned wins
        assert (today / "A_vi_burned.mp4").stat().st_ino == (root / "burned" / "output_vi_burned.mp4").stat().st_ino  # linked, not copied

        # Through the router too: GET /api/jobs/{job_id} once caught this path and answered "Job not found".
        response = TestClient(app.app, base_url="http://localhost").get("/api/jobs/export-done")
        assert response.status_code == 200 and response.json()["done"] == 2, response.text

        result = _export()  # second click: nothing new to copy
        assert (result["copied"], result["skipped"]) == (0, 2), result
        app.JOBS.clear()


def test_same_title_keeps_both_videos():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        os.environ["HOME"] = str(root)
        jobs, paths = [], []
        for jid, data in (("job1", b"one"), ("job2", b"other")):
            path = root / f"{jid}.mp4"
            path.write_bytes(data)
            paths.append(path)
            jobs.append(app.JobState(id=jid, options={"original_stem": "video"}))
        for _ in range(2):  # the second click copies nothing and changes nothing
            for job, path in zip(jobs, paths):
                app._export_output(job, "output_burned_video", path)
            assert {p.name: p.read_bytes() for p in (root / "Downloads").rglob("*.mp4")} == {
                "video_vi_burned.mp4": b"one", "video_vi_burned_job2.mp4": b"other"}
        paths[0].unlink()  # as a re-render does (the export is a hard link)
        paths[0].write_bytes(b"one again")
        app._export_output(jobs[0], "output_burned_video", paths[0])  # replaces its own copy only
        assert {p.read_bytes() for p in (root / "Downloads").rglob("*.mp4")} == {b"one again", b"other"}


def test_one_bad_video_does_not_stop_the_rest():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        os.environ["HOME"] = str(root)
        app.JOBS.clear()
        for jid, stem in (("long", "あ" * 95), ("bad", "bad"), ("fine", "fine/1")):  # 95 x 3 bytes: over the 255 limit
            path = root / f"{jid}.mp4"
            path.write_bytes(jid.encode())
            app.JOBS[jid] = app.JobState(id=jid, status="done", files={"output_burned_video": str(path)}, options={"original_stem": stem})
        real = app._export_output

        def export(job, kind, path):
            if job.id == "bad":
                raise OSError("disk says no")
            return real(job, kind, path)

        app._export_output = export
        try:
            result = _export()
        finally:
            app._export_output = real
        assert (result["done"], result["copied"], result["error"]) == (3, 2, "bad: disk says no"), result
        assert {p.read_bytes() for p in (root / "Downloads").rglob("*.mp4")} == {b"long", b"fine"}
        app.JOBS.clear()


if __name__ == "__main__":
    test_one_bad_video_does_not_stop_the_rest()
    test_export_done()
    test_same_title_keeps_both_videos()
    print("ok")
