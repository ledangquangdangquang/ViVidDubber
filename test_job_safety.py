"""Self-check: nothing loses a finished video or trusts a half-written one. Run: python test_job_safety.py"""
import subprocess
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

import app

SRT = "1\n00:00:00,000 --> 00:00:01,000\nxin chào\n"


def _sandbox(d: str) -> Path:
    root = Path(d)
    app._JOBS_DIR, app._JOBS_FILE = root, root / "jobs.json"
    app._VOICES_DIR, app._CLONED_VOICES_INDEX = root / "voices", root / "voices" / "index.json"
    app._VOICES_DIR.mkdir()
    app.JOBS.clear()
    app.QUEUE_PENDING.clear()
    return root


def _soft_job(root: Path, job_id: str) -> app.JobState:
    (root / job_id).mkdir()
    (root / job_id / "vi.srt").write_text(SRT, encoding="utf-8")
    job = app.JobState(id=job_id, files={"input": str(root / job_id / "input.mp4")},
                       options={"job_mode": "srt", "dub": "false", "export_mode": "soft"})
    app.JOBS[job_id] = job
    return job


def test_failed_step_is_redone_not_skipped():
    with tempfile.TemporaryDirectory() as d:
        root = _sandbox(d)
        job = _soft_job(root, "a")
        job.current_output = str(root / "a" / "vi.srt")  # stale, from before a subtitle edit: must survive

        def disk_full(_video, _srt, out):
            out.write_bytes(b"half")
            raise RuntimeError("No space left on device")

        real = app.mux_soft_subtitles
        try:
            app.mux_soft_subtitles = disk_full
            app._run_job("a")
            assert job.status == "error" and not (root / "a" / "output_vi_soft.mp4").exists()
            assert (root / "a" / "vi.srt").exists()
            app.mux_soft_subtitles = lambda _video, _srt, out: out.write_bytes(b"whole")
            app._run_job("a")
            assert job.status == "done" and Path(job.files["output_video"]).read_bytes() == b"whole"
        finally:
            app.mux_soft_subtitles = real


def test_cancel_in_last_step_deletes_now():
    with tempfile.TemporaryDirectory() as d:
        root = _sandbox(d)
        _soft_job(root, "a")
        real = app.mux_soft_subtitles
        try:
            app.mux_soft_subtitles = lambda _video, _srt, out: (out.write_bytes(b"x"), app.cancel_job("a"))
            app._run_job("a")
        finally:
            app.mux_soft_subtitles = real
        assert "a" not in app.JOBS and not (root / "a").exists()


def test_other_sites_are_refused():
    with tempfile.TemporaryDirectory() as d:
        root = _sandbox(d)
        _soft_job(root, "a").status = "done"
        client = TestClient(app.app, base_url="http://127.0.0.1:8787")
        for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"},
                        {"Origin": "http://evil.example:8787", "Host": "evil.example:8787"}):
            assert client.post("/api/jobs/clear-done", headers=headers).status_code == 403, headers
        assert "a" in app.JOBS
        assert client.get("/api/queue").status_code == 200
        response = client.post("/api/jobs/clear-done", headers={"Origin": "http://127.0.0.1:8787"})
        assert response.json() == {"ok": True, "deleted": 1}


def test_rejected_form_leaves_no_folder():
    with tempfile.TemporaryDirectory() as d:
        root = _sandbox(d)
        client = TestClient(app.app, base_url="http://localhost")
        clip = root.parent / f"{root.name}.mp4"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:d=1", str(clip)], check=True)
        data = clip.read_bytes()
        clip.unlink()
        video = {"file": ("v.mp4", data)}
        before = set(root.iterdir())
        assert client.post("/api/jobs", files=video, data={"job_mode": "transform"}).status_code == 400
        assert client.post("/api/jobs", files=video, data={"job_mode": "srt"}).status_code == 400
        assert client.post("/api/jobs", files={**video, "music_file": ("m.mp3", b"junk")}).status_code == 400
        # fails now, not after Whisper and the translation
        assert client.post("/api/jobs", files={"file": ("v.webm", b"junk")}).status_code == 400
        assert set(root.iterdir()) == before
        texts = '[{"text": "hi", "x": 0.1, "y": 0.1}]'  # free text alone is something to burn
        ok = client.post("/api/jobs", files=video, data={"job_mode": "transform", "layout_texts": texts})
        assert ok.status_code == 200 and (root / ok.json()["id"] / "input.mp4").read_bytes() == data
        srt = client.post("/api/jobs", files={**video, "srt_file": ("s.srt", SRT.encode())}, data={"job_mode": "srt"})
        assert "xin chào" in (root / srt.json()["id"] / "vi.srt").read_text(encoding="utf-8")
        app.JOBS.clear()
        app.QUEUE_PENDING.clear()


def test_voice_used_by_a_job_is_kept():
    with tempfile.TemporaryDirectory() as d:
        root = _sandbox(d)
        for name in ("used", "free"):
            (root / "voices" / f"{name}.wav").write_bytes(b"x")
        app._save_cloned_voices_index({"used": "used.wav", "free": "free.wav"})
        _soft_job(root, "a").options["tts_ref_audio"] = str(root / "voices" / "used.wav")
        for name in ("used", "free"):
            app.delete_clone_voice(name)
        assert (root / "voices" / "used.wav").exists() and not (root / "voices" / "free.wav").exists()
        app.JOBS.clear()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
