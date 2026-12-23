from __future__ import annotations

import argparse
import gc
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
import ipaddress
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import uuid
import zipfile

from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

_DIR = Path(__file__).parent
_JOBS_DIR = _DIR / "jobs"
_JOBS_DIR.mkdir(parents=True, exist_ok=True)
_STATS_FILE = _JOBS_DIR / "stats.json"
_JOBS_FILE = _JOBS_DIR / "jobs.json"  # job list + queue, reloaded on startup
_DONE_VIDEOS_FILE = _JOBS_DIR / "done_videos.txt"  # YouTube ids ever finished; outlives deleted jobs
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")  # yt-dlp colours its errors

MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB
_TIME_RE = re.compile(r"\d+(:\d{1,2}){0,2}(\.\d+)?")  # trim points: 90, 1:30, 1:02:03.5

from pipeline.media import CREDIT_FONTS, CREDIT_POSITIONS, CREDIT_STYLES, TITLE_MAX_CHARS, burn_subtitles, download_video, extract_audio, fits_mp4, has_audio, mux_soft_subtitles, probe_media, remove_section, replace_audio, resolve_video_urls, trim_video, BILI_ID_RE, YT_ID_RE
from pipeline.separate import separate_background
from pipeline.subtitle import SubtitleBlock, parse_srt, split_for_display, srt_time_to_seconds, write_srt
from pipeline.transcribe import FasterWhisperTranscriber, regroup_cues
from pipeline.title_bar import TITLE_TOP, render_title_bar
from pipeline.translate import (
    CLAUDE_NOT_READY, ClaudeTranslator, EnViT5Translator, GeminiTranslator, GoogleTranslator, HuggingFaceTranslator,
    claude_ready,
)
from pipeline.tts import DUB_PHASES, EdgeTTSEngine, VieNeuTTS, create_vietnamese_dub

PREVIEW_TEXT = "Xin chào, đây là bản nghe thử giọng đọc tiếng Việt."


@dataclass
class JobState:
    id: str
    status: str = "queued"
    step: str = "Waiting"
    progress: int = 0
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    files: dict[str, str] = field(default_factory=dict)
    options: dict[str, str] = field(default_factory=dict)
    step_timings: dict[str, float] = field(default_factory=dict)
    translation_warnings: list[str] = field(default_factory=list)
    _current_step_start: float = field(default=0.0, repr=False)
    pause_requested: bool = field(default=False, repr=False)
    cancel_requested: bool = field(default=False, repr=False)
    paused_step: str = field(default="", repr=False)
    current_output: str = field(default="", repr=False)  # output of the step in progress, partial if the server dies


JOBS: dict[str, JobState] = {}
JOBS_LOCK = threading.Lock()

QUEUE_PENDING: list[str] = []
QUEUE_RUNNING: str | None = None
QUEUE_LOCK = threading.Lock()
QUEUE_COND = threading.Condition(QUEUE_LOCK)

_BURNS: dict[str, threading.Thread] = {}  # job id -> its background picture burn, which outlives a pause

_WORKER_STARTED = False
_WORKER_LOCK = threading.Lock()
_SAVE_LOCK = threading.Lock()


def _write_json(path: Path, data, indent: int | None = None) -> None:
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=indent)
        f.flush()
        os.fsync(f.fileno())  # a power cut must not leave an empty file behind the rename
    os.replace(tmp, path)


def _save_jobs() -> None:
    """Write every job to jobs.json so a server restart keeps the queue. Call outside JOBS_LOCK."""
    with _SAVE_LOCK:
        with JOBS_LOCK:
            data = [asdict(job) for job in JOBS.values()]
        _write_json(_JOBS_FILE, data)


def _load_jobs() -> None:
    """Restore jobs.json: an interrupted or queued job goes back in the queue and resumes from its last finished step."""
    if not _JOBS_FILE.exists():
        return
    saved, damaged = [], False
    try:
        rows = json.loads(_JOBS_FILE.read_text(encoding="utf-8"))
    except ValueError:
        rows, damaged = [], True
    for row in rows:
        try:  # one odd row must not lose the others; a field from another version is ignored
            saved.append(JobState(**{k: v for k, v in row.items() if k in JobState.__dataclass_fields__}))
        except (AttributeError, TypeError):
            damaged = True
    if damaged:  # the next save overwrites jobs.json: keep the original
        backup = _JOBS_FILE.with_name(f"jobs.damaged-{int(time.time())}.json")
        shutil.copy2(_JOBS_FILE, backup)
        _log("--------", f"✗ jobs.json is damaged: {len(saved)} job(s) restored, original kept as {backup.name}")
    saved.sort(key=lambda j: (j.status != "running", j.created_at))  # the job that was running goes first
    for job in saved:
        job_dir = Path(job.files.get("input", "")).parent
        if not job_dir.is_dir():
            continue
        if job.cancel_requested and job.status != "done":
            shutil.rmtree(job_dir, ignore_errors=True)
            continue
        job.cancel_requested = False  # saved on a finished job by older versions: its video stays
        if job.status == "running" and job.current_output:
            Path(job.current_output).unlink(missing_ok=True)  # half-written: a resume would take it as done
        if job.status in {"queued", "running"}:
            job.status, job.step = ("paused", "Paused") if job.pause_requested else ("queued", "Waiting")
            job._current_step_start = 0.0  # the downtime is not a step
        job.pause_requested = False
        job.step_timings.pop("Waiting", None)  # logged as a step before the fix above
        JOBS[job.id] = job
        if job.status == "queued":
            QUEUE_PENDING.append(job.id)


def _queue_worker() -> None:
    global QUEUE_RUNNING
    while True:
        with QUEUE_COND:
            while not QUEUE_PENDING:
                QUEUE_COND.wait()
            job_id = QUEUE_PENDING.pop(0)
            QUEUE_RUNNING = job_id
        try:
            _run_job(job_id)
        except Exception:
            traceback.print_exc()
        finally:
            with QUEUE_LOCK:
                QUEUE_RUNNING = None
            _maybe_shutdown()


# Power off once the queue is empty (UI switch in the queue header). Not persisted: a restart leaves it off.
SHUTDOWN_DELAY = 60  # seconds of countdown the UI can cancel
_SHUTDOWN = {"armed": False, "at": None, "error": None}  # at = epoch seconds of the power-off while counting down
_SHUTDOWN_LOCK = threading.Lock()


def _queue_idle() -> bool:
    with QUEUE_LOCK:
        return not QUEUE_PENDING and QUEUE_RUNNING is None


def _poweroff_cmd() -> list[str]:
    if sys.platform == "win32":
        return ["shutdown", "/s", "/t", "0"]
    if sys.platform == "darwin":
        return ["osascript", "-e", 'tell app "System Events" to shut down']
    return ["systemctl", "poweroff"]  # logind lets the local session user do it without sudo


def _maybe_shutdown() -> None:
    """After a job: when switched on and nothing is left to run, count down and power the machine off."""
    with _SHUTDOWN_LOCK:
        if not _SHUTDOWN["armed"] or _SHUTDOWN["at"] or not _queue_idle():
            return
        _SHUTDOWN["at"] = time.time() + SHUTDOWN_DELAY
        _SHUTDOWN["error"] = None
    _log("--------", f"⏻ queue empty: powering off in {SHUTDOWN_DELAY}s (cancel in the UI)")
    threading.Thread(target=_shutdown_countdown, name="shutdown", daemon=True).start()


def _shutdown_countdown() -> None:
    while True:
        time.sleep(1)
        with _SHUTDOWN_LOCK:
            if not _SHUTDOWN["armed"]:  # switched off: countdown dropped
                _SHUTDOWN["at"] = None
                return
            if not _queue_idle():  # a new job came in: wait for it, the next finish starts over
                _SHUTDOWN["at"] = None
                _log("--------", "⏻ new job queued: power-off postponed")
                return
            if time.time() < _SHUTDOWN["at"] or _EXPORT["running"]:  # let a "→ Downloads all" copy finish
                continue
            _SHUTDOWN.update(armed=False, at=None)
        break
    _save_jobs()
    _log("--------", "⏻ powering off")
    try:
        subprocess.run(_poweroff_cmd(), check=True, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", b"") or b""
        with _SHUTDOWN_LOCK:
            _SHUTDOWN["error"] = f"{exc} {detail.decode(errors='replace')}".strip()
        _log("--------", f"✗ power-off failed: {_SHUTDOWN['error']}")


def _shutdown_state() -> dict:
    with _SHUTDOWN_LOCK:
        left = max(0, round(_SHUTDOWN["at"] - time.time())) if _SHUTDOWN["at"] else None
        return {"armed": _SHUTDOWN["armed"], "seconds_left": left, "error": _SHUTDOWN["error"]}


@asynccontextmanager
async def _lifespan(_app):
    global _WORKER_STARTED
    with _WORKER_LOCK:
        if not _WORKER_STARTED:
            _load_jobs()
            threading.Thread(target=_queue_worker, name="job-queue", daemon=True).start()
            _WORKER_STARTED = True
    yield


async def _local_only(request: Request) -> None:
    """No login here, so a web page open in the same browser must not reach the API (it could delete every job).
    Its requests carry a foreign Origin; with DNS rebinding both headers name its own domain, so Host must be
    localhost or an IP address (an IP still works with --host 0.0.0.0)."""
    host, origin = request.headers.get("host", ""), request.headers.get("origin")
    try:
        name = urllib.parse.urlsplit(f"//{host}").hostname or ""
        if name != "localhost":
            ipaddress.ip_address(name)
        allowed = origin is None or urllib.parse.urlsplit(origin).netloc == host
    except ValueError:
        allowed = False
    if not allowed:
        raise HTTPException(status_code=403, detail="Request from another site refused.")


app = FastAPI(title="Vietnamese Video Dubber", lifespan=_lifespan, dependencies=[Depends(_local_only)])


def _enqueue_job(job_id: str, front: bool = False) -> None:
    """Queue a job once (a double click must not run it twice); front = next to run, for [resume]."""
    with QUEUE_LOCK:
        if job_id in QUEUE_PENDING:  # QUEUE_RUNNING may still name it for a moment after its run ended: queue it
            return
        QUEUE_PENDING.insert(0, job_id) if front else QUEUE_PENDING.append(job_id)
        QUEUE_COND.notify()


def _queue_position(job_id: str) -> int | None:
    with QUEUE_LOCK:
        if job_id == QUEUE_RUNNING:
            return 0
        if job_id in QUEUE_PENDING:
            return QUEUE_PENDING.index(job_id) + 1
    return None


def _delete_job(job_id: str) -> bool:
    job_dir = None
    _BURNS.pop(job_id, None)
    with JOBS_LOCK:
        job = JOBS.pop(job_id, None)
    if job:
        job_dir = Path(job.files.get("input", "")).parent
    if job_dir and job_dir.is_dir():
        shutil.rmtree(job_dir, ignore_errors=True)
    if job:
        _save_jobs()
    return job is not None


def _set_job(job_id: str, **updates) -> None:
    with JOBS_LOCK:
        job = JOBS[job_id]
        for key, value in updates.items():
            setattr(job, key, value)
        job.updated_at = time.time()
    _save_jobs()


_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")  # no escape codes in a piped/redirected log
_LOG_COLORS = {"▶": "36", "✓": "32", "↷": "2", "⏸": "33", "✗": "31", "■": "1;32"}


def _log(job_id: str, message: str) -> None:
    stamp, tag = time.strftime('%H:%M:%S'), f"[job {job_id[:8]}]"
    if _COLOR:
        code = _LOG_COLORS.get(message[:1], "0")
        print(f"\033[2m{stamp}\033[0m \033[35m{tag}\033[0m \033[{code}m{message}\033[0m", flush=True)
    else:
        print(f"{stamp} {tag} {message}", flush=True)


def _set_step(job_id: str, step: str, progress: int) -> None:
    now = time.time()
    with JOBS_LOCK:
        job = JOBS[job_id]
        if job._current_step_start > 0 and job.step != "Waiting":  # time in the queue is not processing time
            elapsed = now - job._current_step_start
            job.step_timings[job.step] = round(elapsed, 1)
            _log(job_id, f"✓ {job.step} ({elapsed:.1f}s)")
        if step != "Done":
            _log(job_id, f"▶ {step} [{progress}%]")
        job.step = step
        job.progress = progress
        job.current_output = ""  # the last step's output is complete
        job._current_step_start = now
        job.updated_at = now
    _save_jobs()


def _add_file(job_id: str, kind: str, path: Path) -> None:
    with JOBS_LOCK:
        job = JOBS[job_id]
        job.files = {**job.files, kind: str(path)}
        if job.current_output == str(path):
            job.current_output = ""  # complete: a later error must not delete it
        job.updated_at = time.time()
    _save_jobs()


def _begin_step(job_id: str, step: str, progress: int, done_path: Path | None = None) -> str | None:
    """Mark a step as starting. Returns None=run it, False=skip (already done), 'pause'=paused, 'cancel'=cancelled."""
    with JOBS_LOCK:  # control flags first, also before a skip: a resumed job skips several steps in a row
        job = JOBS[job_id]
        control = "cancel" if job.cancel_requested else "pause" if job.pause_requested else None
    if control == "cancel":
        _log(job_id, f"✗ cancelled before {step}")
        return control
    if control == "pause":
        _set_step(job_id, step, progress)  # closes the last step's timing; the row shows where it stopped
        with JOBS_LOCK:
            JOBS[job_id].status = "paused"
            JOBS[job_id].paused_step = step
        _log(job_id, f"⏸ paused before {step}")
        _save_jobs()
        return control
    if done_path is not None and done_path.exists():
        _log(job_id, f"↷ {step}: skipped, {done_path.name} already exists")
        return False
    _set_step(job_id, step, progress)
    with JOBS_LOCK:
        JOBS[job_id].current_output = str(done_path or "")
    _save_jobs()
    return None


def _mark_done(job_id: str) -> bool:
    """Finish a job; False when it was cancelled during its last step (then it is deleted, as the user asked)."""
    with JOBS_LOCK:
        job = JOBS[job_id]
        cancelled = job.cancel_requested
        if not cancelled:
            job.status, job.pause_requested, job.updated_at = "done", False, time.time()
    if cancelled:
        _log(job_id, "✗ cancelled during the last step")
        _delete_job(job_id)
        return False
    _save_jobs()
    return True


def _job_payload(job: JobState) -> dict:
    payload = asdict(job)
    payload.pop("_current_step_start", None)
    payload.pop("cancel_requested", None)
    payload.pop("paused_step", None)
    payload.pop("current_output", None)
    payload["downloads"] = {
        name: f"/api/jobs/{job.id}/download/{name}"
        for name, path in job.files.items()
        if Path(path).is_file()
    }
    if job.status == "queued":
        total_elapsed = 0.0
    elif job.status == "running":
        total_elapsed = sum(job.step_timings.values()) + (time.time() - job._current_step_start if job._current_step_start else 0)
    else:
        total_elapsed = sum(job.step_timings.values())
    payload["total_elapsed"] = round(total_elapsed, 1)
    return payload


def _safe_suffix(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return suffix if suffix in {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"} else ".mp4"


MAX_MUSIC_BYTES = 100 * 1024 * 1024


def _save_music(upload: UploadFile, dest_dir: Path) -> Path:
    """Save an uploaded background-music track as is (ffmpeg reads any format) after checking it has audio."""
    suffix = Path(upload.filename or "").suffix.lower()
    path = dest_dir / f"music{suffix if suffix in {'.mp3', '.wav', '.m4a', '.aac', '.ogg', '.opus', '.flac'} else ''}"
    data = upload.file.read(MAX_MUSIC_BYTES + 1)
    if len(data) > MAX_MUSIC_BYTES:
        raise HTTPException(status_code=413, detail="File nhạc nền quá lớn (tối đa 100 MB).")
    path.write_bytes(data)
    try:
        ok = has_audio(path)
    except Exception:
        ok = False
    if not ok:
        path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="File nhạc nền không đọc được (cần mp3, wav, m4a…).")
    return path


MAX_CLONE_REF_BYTES = 25 * 1024 * 1024  # 25 MB, ref clips are a few seconds
_VOICES_DIR = _DIR / "voices"
_VOICES_DIR.mkdir(parents=True, exist_ok=True)
_CLONED_VOICES_INDEX = _VOICES_DIR / "cloned_voices.json"


def _load_cloned_voices() -> dict[str, str]:
    if not _CLONED_VOICES_INDEX.exists():
        return {}
    try:
        return json.loads(_CLONED_VOICES_INDEX.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cloned_voices_index(index: dict[str, str]) -> None:
    _write_json(_CLONED_VOICES_INDEX, index, indent=2)


def _resolve_clone_ref_path(name: str) -> str | None:
    filename = _load_cloned_voices().get(name)
    if not filename:
        return None
    path = _VOICES_DIR / filename
    return str(path) if path.exists() else None


MAX_CLONE_REF_SECONDS = 8  # longer clips don't clone better, just slow things down


def _save_clone_ref(upload: UploadFile, dest_dir: Path) -> Path:
    """Save an uploaded voice-clone reference clip as WAV; caller must unlink it when done.

    VieNeu reads ref clips with libsndfile, which can't decode .m4a/AAC — always
    transcode through ffmpeg so any input format the browser gives us works, and
    cut it down to MAX_CLONE_REF_SECONDS in the same pass.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    stem = uuid.uuid4().hex[:12]
    raw_suffix = Path(upload.filename or "").suffix or ".bin"
    raw_path = dest_dir / f"{stem}_raw{raw_suffix}"
    data = upload.file.read(MAX_CLONE_REF_BYTES + 1)
    if len(data) > MAX_CLONE_REF_BYTES:
        raise HTTPException(status_code=413, detail="File giọng mẫu quá lớn (tối đa 25 MB).")
    raw_path.write_bytes(data)

    wav_path = dest_dir / f"{stem}.wav"
    result = subprocess.run(
        ["ffmpeg", "-y", "-i", str(raw_path), "-t", str(MAX_CLONE_REF_SECONDS),
         "-ar", "24000", "-ac", "1", str(wav_path)],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=300,
    )
    raw_path.unlink(missing_ok=True)
    if result.returncode != 0 or not wav_path.exists():
        raise HTTPException(status_code=400, detail="Không đọc được file giọng mẫu. Thử file WAV/MP3 khác.")
    return wav_path


@app.get("/", response_class=HTMLResponse)
def index():
    return (_DIR / "web.html").read_text(encoding="utf-8")


@app.get("/tokens.css")
def design_tokens():
    # no-cache = revalidate by ETag each load; without it browsers kept a stale copy after edits
    return FileResponse(_DIR / "tokens.css", media_type="text/css", headers={"Cache-Control": "no-cache"})


@app.get("/fonts/{name}")
def font_file(name: str):
    path = _DIR / "assets" / "fonts" / Path(name).name  # basename only: no path traversal
    if path.suffix != ".woff2" or not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type="font/woff2", headers={"Cache-Control": "max-age=604800"})


@app.get("/favicon.ico")
def favicon():
    return FileResponse(_DIR / "assets" / "favicon.svg", media_type="image/svg+xml")


@app.get("/favicon.svg")
def favicon_svg():
    return FileResponse(_DIR / "assets" / "favicon.svg", media_type="image/svg+xml")


@app.get("/favicon-badge.svg")
def favicon_badge_svg():
    return FileResponse(_DIR / "assets" / "favicon-badge.svg", media_type="image/svg+xml")


@app.get("/api/config")
def config():
    return {
        "ok": True,
        "translation_providers": ["google", "gemini", "claude", "huggingface", "envit5"],
        "gemini_key": bool(os.environ.get("GEMINI_API_KEY")),
        "claude_ready": claude_ready(),
    }


@app.get("/api/stats")
def stats():
    """Video duration vs. dub/total completion time, one row per finished dub job, per GPU config."""
    return _read_stats_file(_STATS_FILE)


@app.get("/api/clone-voices")
def list_clone_voices():
    return {"voices": sorted(_load_cloned_voices().keys())}


def _drop_voice_file(filename: str) -> None:
    """Delete a saved voice's clip unless a job still reads it (re-voicing an edited line needs it)."""
    # shortcut: a kept clip (< 1 MB) is never cleaned up later, sweep voices/ at startup if they pile up
    path = _VOICES_DIR / filename
    with JOBS_LOCK:
        used = any(j.options.get("tts_ref_audio") == str(path) for j in JOBS.values())
    if not used:
        path.unlink(missing_ok=True)


@app.post("/api/clone-voices")
def save_clone_voice(name: str = Form(...), file: UploadFile = File(...)):
    name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Cần đặt tên cho giọng.")
    wav_path = _save_clone_ref(file, _VOICES_DIR)
    index = _load_cloned_voices()
    old_filename = index.get(name)
    index[name] = wav_path.name
    _save_cloned_voices_index(index)
    if old_filename and old_filename != wav_path.name:
        _drop_voice_file(old_filename)
    return {"voices": sorted(index.keys())}


@app.delete("/api/clone-voices/{name}")
def delete_clone_voice(name: str):
    index = _load_cloned_voices()
    filename = index.pop(name, None)
    if filename is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy giọng.")
    _save_cloned_voices_index(index)
    _drop_voice_file(filename)
    return {"voices": sorted(index.keys())}


@lru_cache(maxsize=32)
def _synthesize_preview(tts_provider: str, tts_voice: str, ref_audio: str | None = None) -> bytes:
    engine = VieNeuTTS(default_voice=tts_voice, ref_audio=ref_audio) if tts_provider == "vieneu" else EdgeTTSEngine(default_voice=tts_voice)
    wav_bytes, _duration, _latency = engine.synthesize(PREVIEW_TEXT, voice=tts_voice)
    return wav_bytes


@app.post("/api/preview-voice")
def preview_voice(
    tts_provider: str = Form("edge"),
    tts_voice: str = Form("vi-VN-HoaiMyNeural"),
    clone_ref_audio: UploadFile = File(None),
    clone_voice_name: str = Form(""),
):
    ref_path = None
    cleanup_ref = False
    try:
        if clone_ref_audio is not None and clone_ref_audio.filename:
            ref_path = _save_clone_ref(clone_ref_audio, _JOBS_DIR / "preview_ref")
            cleanup_ref = True
        elif clone_voice_name.strip():
            saved = _resolve_clone_ref_path(clone_voice_name.strip())
            if saved is None:
                raise HTTPException(status_code=404, detail="Không tìm thấy giọng đã lưu.")
            ref_path = Path(saved)
        wav_bytes = _synthesize_preview(tts_provider, tts_voice, ref_audio=str(ref_path) if ref_path else None)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Không tạo được giọng thử: {exc}")
    finally:
        if ref_path and cleanup_ref:
            ref_path.unlink(missing_ok=True)
    return Response(content=wav_bytes, media_type="audio/wav")


@app.post("/api/resolve")
def resolve_url(video_url: str = Form("")):
    urls = video_url.split()  # one or more links, whitespace/newline separated
    if not urls:
        raise HTTPException(status_code=400, detail="No URL provided.")
    items, seen = [], set()
    for url in urls:
        try:
            found = resolve_video_urls(url)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Failed to resolve URL {url}: {_ANSI_RE.sub('', str(exc))}")
        for item in found:
            if _video_id(item[0]) not in seen:
                seen.add(_video_id(item[0]))
                items.append(item)
    status = _video_statuses()
    return {"videos": [{"url": u, "title": t, "channel": c, "status": status.get(_video_id(u))} for u, t, c in items]}


def _video_id(url: str) -> str:
    """YouTube id, Bilibili BV id (+ `_p<n>` for part 2+ of a multi-part video), else the URL itself."""
    if m := YT_ID_RE.search(url):
        return m.group(1)
    if m := BILI_ID_RE.search(url):
        part = re.search(r"[?&]p=(\d+)", url)
        return m.group(1) + (f"_p{part.group(1)}" if part and part.group(1) != "1" else "")
    return url


def _mark_video_done(url: str) -> None:
    if url:
        with _DONE_VIDEOS_FILE.open("a", encoding="utf-8") as f:
            f.write(_video_id(url) + "\n")


def _video_statuses() -> dict[str, str]:
    """YouTube id -> 'done' (ever dubbed) or 'queued' (a job for it is still in the list). The UI unticks both."""
    with JOBS_LOCK:
        status = {
            _video_id(j.options["video_url"]): "done" if j.status == "done" else "queued"
            for j in sorted(JOBS.values(), key=lambda j: j.status == "done")  # done wins over a re-queued copy
            if j.options.get("video_url") and j.status != "error"
        }
    try:
        status.update(dict.fromkeys(_DONE_VIDEOS_FILE.read_text(encoding="utf-8").split(), "done"))
    except OSError:
        pass
    return status


@app.post("/api/jobs")
def create_job(
    file: UploadFile = File(None),
    video_url: str = Form(""),
    target_lang: str = Form("vi"),
    source_lang: str = Form("en"),
    video_height: int = Form(1080),
    whisper_model: str = Form("large-v3-turbo"),
    whisper_device: str = Form("cuda"),
    whisper_compute_type: str = Form(""),
    export_mode: str = Form("burn"),
    job_mode: str = Form("full"),
    srt_file: UploadFile = File(None),
    subtitle_font_size: int = Form(15),
    translate: str = Form("true"),
    translation_provider: str = Form("huggingface"),
    translate_device: str = Form("cuda"),
    dub: str = Form("true"),
    tts_voice: str = Form("Thanh Bình"),
    tts_provider: str = Form("vieneu"),
    tts_device: str = Form("cuda"),
    background_volume: float = Form(0.1),
    voice_volume: float = Form(2.0),
    separate_vocals: str = Form("false"),
    music_file: UploadFile = File(None),
    music_volume: float = Form(0.15),
    separate_device: str = Form("cuda"),
    review_srt: str = Form("false"),
    skip_sponsors: str = Form("false"),
    flip: str = Form("false"),
    cover_bottom: float = Form(0.0),
    show_source: str = Form("false"),
    source_credit: str = Form(""),
    credit_position: str = Form("tl"),
    credit_style: str = Form("emboss"),
    credit_font: str = Form("sans"),
    credit_opacity: float = Form(1.0),
    vertical: str = Form("false"),
    vertical_layout: str = Form("fit"),
    title_bar: str = Form("false"),
    layout_title: str = Form(""),
    layout_credit: str = Form(""),
    layout_sub: str = Form(""),
    layout_texts: str = Form(""),
    title_top: str = Form(""),
    title_bottom: str = Form(""),
    trim_start: str = Form(""),
    trim_end: str = Form(""),
    clone_ref_audio: UploadFile = File(None),
    clone_voice_name: str = Form(""),
):
    if export_mode not in {"soft", "burn"}:
        raise HTTPException(status_code=400, detail="Unsupported subtitle export mode.")
    if job_mode not in {"full", "transform", "srt"}:
        raise HTTPException(status_code=400, detail="Unsupported job mode.")
    if translation_provider not in {"google", "gemini", "claude", "envit5", "huggingface"}:
        raise HTTPException(status_code=400, detail="Unsupported translation provider.")
    if translation_provider == "gemini" and not os.environ.get("GEMINI_API_KEY"):
        raise HTTPException(status_code=400, detail="Chưa có GEMINI_API_KEY: đặt biến môi trường rồi khởi động lại server.")
    if translation_provider == "claude" and not claude_ready():
        raise HTTPException(status_code=400, detail=CLAUDE_NOT_READY)
    if video_height not in {360, 480, 720, 1080}:
        raise HTTPException(status_code=400, detail="Unsupported video resolution.")
    if source_lang not in {"en", "zh", "ja"}:
        raise HTTPException(status_code=400, detail="Unsupported source language.")
    if source_lang != "en" and translation_provider == "envit5":
        raise HTTPException(status_code=400, detail="EnViT5 chỉ dịch từ tiếng Anh. Chọn Google hoặc Hy-MT2.")
    trim_start, trim_end = trim_start.strip(), trim_end.strip()
    if any(t and not _TIME_RE.fullmatch(t) for t in (trim_start, trim_end)):
        raise HTTPException(status_code=400, detail="Thời điểm cắt không hợp lệ (vd: 90, 1:30, 1:02:03).")
    if not file and not video_url.strip():
        raise HTTPException(status_code=400, detail="Provide a video file or a YouTube URL.")
    vertical = "true" if vertical == "true" else "false"
    # positions dragged on the black stage before the job ran ("" = default place); checked before the job dir exists
    layout_title, layout_credit, layout_sub = (_form_fractions(layout_title, 2), _form_fractions(layout_credit, 2),
                                               _form_fractions(layout_sub, 1))
    try:
        layout_texts = _layout_texts(json.loads(layout_texts) if layout_texts.strip() else None)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Dòng chữ thêm vào không hợp lệ.")
    vertical_layout = "crop" if vertical_layout == "crop" else "fit"
    title_top, title_bottom = " ".join(title_top.split()), " ".join(title_bottom.split())
    if max(len(title_top), len(title_bottom)) > TITLE_MAX_CHARS:  # drawtext can't wrap: longer won't fit the band
        raise HTTPException(status_code=400, detail=f"Tiêu đề dài quá {TITLE_MAX_CHARS} ký tự.")

    srt_blocks = None
    if job_mode == "transform":
        dub = "false"
        translate = "false"
        export_mode = "burn"
        if (flip != "true" and show_source != "true" and cover_bottom <= 0 and vertical != "true" and title_bar != "true"
                and not trim_start and not trim_end and not layout_texts):
            raise HTTPException(status_code=400, detail="Transform không có gì để làm: bật flip, cre, làm mờ, video dọc, thêm chữ hoặc cắt đoạn.")
    elif job_mode == "srt":
        translate = "false"
        if srt_file is None or not srt_file.filename:
            raise HTTPException(status_code=400, detail="Vui lòng tải lên file phụ đề .srt.")
        srt_bytes = srt_file.file.read()
        if not srt_bytes.strip():
            raise HTTPException(status_code=400, detail="File phụ đề .srt rỗng.")
        srt_blocks = parse_srt(srt_bytes.decode("utf-8-sig", errors="replace"))
        if not srt_blocks:
            raise HTTPException(status_code=400, detail="Không tìm thấy block phụ đề nào trong file .srt.")
    has_srt = srt_blocks is not None

    ref_audio_path = ""
    clone_upload = clone_ref_audio is not None and bool(clone_ref_audio.filename)
    if clone_voice_name.strip() and not clone_upload:
        ref_audio_path = _resolve_clone_ref_path(clone_voice_name.strip()) or ""
        if not ref_audio_path:
            raise HTTPException(status_code=404, detail="Không tìm thấy giọng đã lưu.")
    if clone_upload or ref_audio_path:
        tts_provider = "vieneu"  # cloning is a VieNeu-only feature

    video_url = video_url.strip()
    if not video_url and file.size and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large.")

    job_id = uuid.uuid4().hex[:12]
    job_dir = _JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    source_title = None
    music_path = ""
    try:
        if video_url:
            input_path = job_dir / "input.mp4"
        else:
            input_path = job_dir / f"input{_safe_suffix(file.filename or '')}"
            with input_path.open("wb") as out:
                shutil.copyfileobj(file.file, out, 1024 * 1024)
            source_title = Path(file.filename or "input").stem
            # Transform and trim re-encode the picture; every other job copies it into an MP4 as it is.
            if job_mode != "transform" and not trim_start and not trim_end and not fits_mp4(input_path):
                raise HTTPException(status_code=400, detail=(
                    "Video này không ghép được vào MP4 (vd. WebM VP8) hoặc file bị hỏng. Đổi sang MP4 rồi thử lại."))
        if has_srt:
            (job_dir / "vi.srt").write_text(write_srt(srt_blocks), encoding="utf-8")
        if clone_upload:
            ref_audio_path = str(_save_clone_ref(clone_ref_audio, job_dir))
        if dub == "true" and music_file is not None and music_file.filename:
            music_path = str(_save_music(music_file, job_dir))
    except Exception:  # bad clip, disk full: no job will ever own this folder
        shutil.rmtree(job_dir, ignore_errors=True)
        raise

    init_files = {"input": str(input_path)}
    if has_srt:
        init_files["vi_srt"] = str(job_dir / "vi.srt")
    state = JobState(
        id=job_id,
        files=init_files,
        _current_step_start=time.time(),
        options={
            "target_lang": target_lang,
            "source_lang": source_lang,
            "whisper_model": whisper_model,
            "whisper_device": whisper_device,
            "whisper_compute_type": whisper_compute_type,
            "export_mode": export_mode,
            "job_mode": job_mode,
            "has_srt": "true" if has_srt else "false",
            "subtitle_font_size": str(subtitle_font_size),
            "translate": translate,
            "translation_provider": translation_provider,
            "translate_device": translate_device,
            "dub": dub,
            "tts_voice": tts_voice,
            "tts_provider": tts_provider,
            "tts_device": tts_device,
            "tts_ref_audio": ref_audio_path,
            # shown in the UI's job details; empty for a one-off uploaded sample
            "clone_voice_name": "" if clone_upload else clone_voice_name.strip(),
            "background_volume": str(background_volume),
            "voice_volume": str(voice_volume),
            "separate_vocals": "true" if separate_vocals == "true" else "false",
            "separate_device": "cuda" if separate_device == "cuda" else "cpu",
            "music_audio": music_path,
            "music_volume": str(max(0.0, min(1.0, music_volume))),
            "review_srt": "true" if review_srt == "true" else "false",
            "skip_sponsors": "true" if skip_sponsors == "true" else "false",
            "flip": flip,
            "cover_bottom": str(max(0.0, min(0.4, cover_bottom))),
            "show_source": show_source,
            "source_credit": source_credit.strip()[:100],
            "credit_position": credit_position if credit_position in CREDIT_POSITIONS else "tl",
            "credit_style": credit_style if credit_style in CREDIT_STYLES else "emboss",
            "credit_font": credit_font if credit_font in CREDIT_FONTS else "sans",
            "credit_opacity": str(max(0.1, min(1.0, credit_opacity))),
            "vertical": vertical,
            "vertical_layout": vertical_layout,
            "title_bar": "true" if title_bar == "true" else "false",
            "layout_title": layout_title,
            "layout_credit": layout_credit,
            "layout_sub": layout_sub,
            "layout_texts": layout_texts,
            "title_top": title_top,
            "title_bottom": title_bottom,
            "trim_start": trim_start,
            "trim_end": trim_end,
            "video_url": video_url,
            "video_height": video_height,
            "original_stem": source_title,
        },
    )
    with JOBS_LOCK:
        JOBS[job_id] = state
    _save_jobs()

    _enqueue_job(job_id)
    return _job_payload(state)


# "→ Downloads all" copies run in a thread (a big batch takes minutes); the UI polls GET for progress.
_EXPORT = {"running": False, "done": 0, "total": 0, "copied": 0, "skipped": 0, "folders": [], "error": None}
_EXPORT_LOCK = threading.Lock()


@app.post("/api/jobs/export-done")
def export_done():
    """Start copying the final video (burned > dub > soft) of every finished job to ~/Downloads/ViVidDubber-<today>/."""
    with JOBS_LOCK:
        done = [j for j in JOBS.values() if j.status == "done"]
    todo = []
    for job in done:
        kind = next((k for k in ("output_burned_video", "output_dubbed_video", "output_video")
                     if Path(job.files.get(k, "")).is_file()), None)
        if kind:
            todo.append((job, kind, Path(job.files[kind])))
    with _EXPORT_LOCK:
        if _EXPORT["running"]:  # a second click while copying just shows the running export
            return dict(_EXPORT)
        _EXPORT.update(running=True, done=0, total=len(todo), copied=0, skipped=0, folders=[], error=None)
    threading.Thread(target=_export_all, args=(todo,), name="export-done", daemon=True).start()
    return dict(_EXPORT)


@app.get("/api/jobs/export-done")
def export_status():
    with _EXPORT_LOCK:
        return dict(_EXPORT)


def _export_all(todo: list[tuple[JobState, str, Path]]) -> None:
    folders = set()
    try:
        for job, kind, path in todo:
            try:
                dest, new = _export_output(job, kind, path)
            except Exception as exc:  # one video that can't be copied must not hold back the others
                with _EXPORT_LOCK:
                    _EXPORT["done"] += 1
                    _EXPORT["error"] = f"{_file_stem(job, path)}: {exc}"
                continue
            folders.add(str(dest.parent))
            with _EXPORT_LOCK:
                _EXPORT["done"] += 1
                _EXPORT["copied" if new else "skipped"] += 1
                _EXPORT["folders"] = sorted(folders)
    finally:
        with _EXPORT_LOCK:
            _EXPORT["running"] = False


@app.get("/api/jobs/download-all")
def download_all():
    """Zip the dub+Vietnamese-sub output (burned > soft) of every finished job."""
    with JOBS_LOCK:
        jobs = list(JOBS.values())

    entries: list[tuple[str, str, Path]] = []
    for job in jobs:
        if job.status != "done":
            continue
        raw_path = job.files.get("output_burned_video") or job.files.get("output_dubbed_video")
        if not raw_path or not Path(raw_path).is_file():
            continue
        stem = _file_stem(job, Path(raw_path))
        suffix = "_vi_dub" if job.options.get("dub") == "true" else "_vi_burned"
        entries.append((job.id, stem + suffix, Path(raw_path)))

    if not entries:
        raise HTTPException(status_code=404, detail="Chưa có video nào lồng tiếng xong để nén.")

    # In jobs/ because /tmp can be tmpfs (RAM); unnamed, so the OS reclaims it on close or crash.
    tmp = tempfile.TemporaryFile(suffix=".zip", dir=_JOBS_DIR)
    used_names: set[str] = set()
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as zf:
            for job_id, stem, path in entries:
                name = f"{stem}{path.suffix}"
                if name in used_names:
                    name = f"{stem}_{job_id[:8]}{path.suffix}"
                used_names.add(name)
                zf.write(path, arcname=name)
        size = tmp.tell()
        tmp.seek(0)
    except BaseException:
        tmp.close()
        raise

    return StreamingResponse(
        iter(lambda: tmp.read(1024 * 1024), b""),
        media_type="application/zip",
        headers={
            "Content-Length": str(size),
            "Content-Disposition": 'attachment; filename="vivid_dub_all.zip"',
        },
        background=BackgroundTask(tmp.close),
    )


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return _job_payload(job)


@app.get("/api/queue")
def get_queue():
    with JOBS_LOCK:
        payloads = {jid: _job_payload(j) for jid, j in JOBS.items()}

    for jid, payload in payloads.items():
        payload["queue_position"] = _queue_position(jid)

    with QUEUE_LOCK:
        running = QUEUE_RUNNING
        pending = list(QUEUE_PENDING)

    order = []
    if running and running in payloads:
        order.append(running)
    order += [jid for jid in pending if jid in payloads and jid not in order]
    remaining = [jid for jid in payloads if jid not in order]
    remaining.sort(key=lambda jid: payloads[jid]["created_at"], reverse=True)
    order += remaining
    return {"jobs": [payloads[jid] for jid in order], "running": running, "shutdown": _shutdown_state()}


@app.post("/api/shutdown")
def set_shutdown(armed: bool = Body(..., embed=True)):
    """Switch "power off when the queue is done" on/off; off also cancels a running countdown."""
    with _SHUTDOWN_LOCK:
        _SHUTDOWN["armed"] = bool(armed)
        _SHUTDOWN["error"] = None
    # Only the end of a job starts the countdown: switching it on with an idle queue waits for the next batch.
    _log("--------", f"⏻ power off when the queue is done: {'on' if armed else 'off'}")
    return _shutdown_state()


def _job_status(job_id: str) -> str | None:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        return job.status if job else None


@app.post("/api/jobs/retry-errors")
def retry_errors():
    """Re-queue every failed job; it resumes from its last finished step."""
    with JOBS_LOCK:
        failed = sorted((j for j in JOBS.values() if j.status == "error"), key=lambda j: j.created_at)
        for job in failed:
            _requeue(job)
    _save_jobs()
    for job in failed:
        _enqueue_job(job.id)
    return {"ok": True, "retried": len(failed)}


@app.post("/api/jobs/clear-done")
def clear_done():
    """Delete every finished job and its folder; failed jobs stay so they can be retried."""
    with JOBS_LOCK:
        done = [jid for jid, j in JOBS.items() if j.status == "done"]
    for jid in done:
        _delete_job(jid)
    return {"ok": True, "deleted": len(done)}


@app.post("/api/jobs/{job_id}/pause")
def pause_job(job_id: str):
    status = _job_status(job_id)
    if status is None:
        raise HTTPException(status_code=404, detail="Job not found")
    with QUEUE_LOCK:
        waiting = job_id in QUEUE_PENDING
        if waiting:
            QUEUE_PENDING.remove(job_id)
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if waiting:
            job.status, job.step, job.updated_at = "paused", "Paused", time.time()
        elif job.status in {"queued", "running"}:  # queued but not waiting: the worker is just picking it up
            job.pause_requested, job.updated_at = True, time.time()
        status = job.status  # done / failed in the meantime: stays as it is
    _save_jobs()
    return {"ok": True, "status": status}


@app.post("/api/jobs/{job_id}/resume")
def resume_job(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        requeue = job.status == "paused"
        if job.status == "running" and job.pause_requested:  # pause not reached yet: just keep going
            job.pause_requested = False
            job.updated_at = time.time()
        elif requeue:
            if job.options.pop("review_pending", None):
                job.options["reviewed"] = "true"  # [resume] on a review stop = keep the translation as is
            job.status = "queued"
            job.pause_requested = False
            job.step = "Waiting"
            job.updated_at = time.time()
        status = job.status
    _save_jobs()
    if requeue:
        _enqueue_job(job_id, front=True)  # the user asked for this one: it runs next, not after the whole queue
    return {"ok": True, "status": status}


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    with JOBS_LOCK:  # check and flag together: the job may finish in between
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        running = job.status == "running"
        if running:
            job.cancel_requested = True
            job.updated_at = time.time()
    if running:
        _save_jobs()
        return {"ok": True, "status": "cancelling"}
    with QUEUE_LOCK:
        if job_id in QUEUE_PENDING:
            QUEUE_PENDING.remove(job_id)
    if _delete_job(job_id):
        return {"ok": True, "status": "cancelled"}
    raise HTTPException(status_code=404, detail="Job not found")


def _subtitle_paths(job_id: str) -> tuple[Path, Path]:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        vi_srt, original_srt = Path(job.files.get("vi_srt", "")), Path(job.files.get("original_srt", ""))
    if not vi_srt.is_file():
        raise HTTPException(status_code=404, detail="Job chưa có phụ đề tiếng Việt.")
    return vi_srt, original_srt


@app.get("/api/jobs/{job_id}/subtitles")
def get_subtitles(job_id: str):
    vi_srt, original_srt = _subtitle_paths(job_id)
    # Translation keeps every timestamp, so the source line is found by its slot (none in .srt mode).
    source = {(b.start, b.end): b.text for b in parse_srt(original_srt.read_text(encoding="utf-8"))} if original_srt.is_file() else {}
    opts = JOBS[job_id].options
    return {"blocks": [
        {"start": b.start, "end": b.end, "text": b.text, "source": source.get((b.start, b.end), "")}
        for b in parse_srt(vi_srt.read_text(encoding="utf-8"))
    ], "title": opts.get("title_vi", "") if _title_bar_on(opts) else None, "title_source": opts.get("original_stem", "")}


TITLE_BAR_MAX_CHARS = 150


@app.post("/api/jobs/{job_id}/subtitles")
def save_subtitles(job_id: str, texts: list[str] = Body(..., embed=True), title: str | None = Body(None)):
    """Rewrite vi.srt's texts (timestamps stay) and queue the job: a review stop continues to the dub; a finished
    job renders again from the mux step, and the TTS cache (keyed by text) re-voices only the edited lines."""
    vi_srt, _ = _subtitle_paths(job_id)
    blocks = parse_srt(vi_srt.read_text(encoding="utf-8"))
    if len(texts) != len(blocks):
        raise HTTPException(status_code=400, detail=f"Cần {len(blocks)} dòng, nhận {len(texts)}.")
    texts = [" ".join(t.split()) for t in texts]  # a blank line inside a cue would end the SRT block
    for i, text in enumerate(texts, 1):
        if not text or len(text) > 500:
            raise HTTPException(status_code=400, detail=f"Dòng {i}: {'trống' if not text else 'dài quá 500 ký tự'}.")
    title = " ".join(title.split()) if isinstance(title, str) else None  # a direct call (tests) gets the Body default
    if title and len(title) > TITLE_BAR_MAX_CHARS:
        raise HTTPException(status_code=400, detail=f"Tiêu đề dài quá {TITLE_BAR_MAX_CHARS} ký tự.")
    with JOBS_LOCK:
        job = JOBS[job_id]
        if job.status in {"queued", "running"}:
            raise HTTPException(status_code=409, detail="Job đang chạy hoặc đang chờ; dừng nó trước khi sửa phụ đề.")
        vi_srt.write_text(write_srt([SubtitleBlock(b.index, b.start, b.end, t) for b, t in zip(blocks, texts)]), encoding="utf-8")
        if not job.options.get("review_pending"):  # past the review stop: drop every output built from the old subtitles
            _drop_outputs(job)
        if title is not None and _title_bar_on(job.options):
            if title:
                job.options["title_vi"] = title
            else:  # empty: translate the video title again
                job.options.pop("title_vi", None)
        job.options.pop("review_pending", None)
        job.options["reviewed"] = "true"
        _requeue(job)
    _save_jobs()
    _enqueue_job(job_id)
    return {"ok": True, "status": "queued"}


_OUTPUT_KINDS = ("output_video", "output_dubbed_video", "output_burned_video")


def _job_folder(job: JobState) -> Path:
    return Path(job.files["input"]).parent if job.files.get("input") else _JOBS_DIR / job.id


def _requeue(job: JobState) -> None:
    """Back to waiting, as if new. Call under JOBS_LOCK, then _save_jobs() and _enqueue_job()."""
    job.status, job.step, job.error, job.progress = "queued", "Waiting", None, 0
    job.pause_requested = False
    job.updated_at = time.time()


def _drop_outputs(job: JobState) -> None:
    """Delete the output videos so the next run renders them again; every earlier step is skipped by its existing
    file and the TTS cache re-voices only changed lines. Call under JOBS_LOCK."""
    for kind in _OUTPUT_KINDS:
        if kind in job.files:
            Path(job.files.pop(kind)).unlink(missing_ok=True)
    (_job_folder(job) / "burned_video_only.mp4").unlink(missing_ok=True)
    for key in ("cut_start", "cut_end", "cut_pending"):  # the new render is the whole video again
        job.options.pop(key, None)
    job.options["redub"] = "true"  # no stats.json row: the timings would not be a full run
    job.options["picture_stale"] = "true"  # a background burn still running would put the old picture back


@app.post("/api/jobs/{job_id}/rebuild")
def rebuild_job(job_id: str):
    """Render a finished job's videos again with the current code (e.g. a new title bar or burn look)."""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if job.status != "done":
            raise HTTPException(status_code=409, detail="Chỉ làm lại được job đã xong.")
        _drop_outputs(job)
        _requeue(job)
    _save_jobs()
    _enqueue_job(job_id)
    return {"ok": True, "status": "queued"}


@app.post("/api/jobs/{job_id}/open")
def open_job_folder(job_id: str):
    """Show the job's final video (or its folder) in the desktop file manager: server and browser share this machine."""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        final = next((Path(job.files[k]) for k in ("output_burned_video", "output_dubbed_video", "output_video")
                      if Path(job.files.get(k, "")).is_file()), None)
        folder = _job_folder(job)
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail="Job không còn thư mục.")
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", f"/select,{final}"] if final else ["explorer", str(folder)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(final)] if final else ["open", str(folder)])
        elif not (final and subprocess.run(  # freedesktop "show this file" (Nautilus, Dolphin, Nemo, Thunar…)
                ["dbus-send", "--session", "--dest=org.freedesktop.FileManager1", "--type=method_call",
                 "/org/freedesktop/FileManager1", "org.freedesktop.FileManager1.ShowItems",
                 f"array:string:{final.resolve().as_uri()}", "string:"], capture_output=True, timeout=5).returncode == 0):
            subprocess.Popen(["xdg-open", str(folder)])
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(status_code=500, detail=f"Không mở được trình quản lý file: {exc}")
    return {"ok": True, "path": str(final or folder)}


SUB_MARGIN_DEFAULT = 10 / 288  # libass's MarginV for an SRT (PlayResY 288): measured 39 px under the text at 1080p


def _layout_args(opts: dict) -> dict:
    """burn_subtitles kwargs for the positions dragged in the layout editor; {} for the ones left at their default."""
    def pair(key):
        return tuple(float(v) for v in opts[key].split(",")) if opts.get(key) else None
    out = {"title_xy": pair("layout_title"), "credit_xy": pair("layout_credit"),
           "sub_margin": float(opts["layout_sub"]) if opts.get("layout_sub") else None,
           "texts": json.loads(opts["layout_texts"]) if opts.get("layout_texts") else None}
    return {k: v for k, v in out.items() if v is not None}


def _layout_input(job: JobState) -> Path:
    """The picture the burn starts from: the cut copy when the job was trimmed, else the input."""
    folder = _job_folder(job)
    trimmed = folder / "trimmed.mp4"
    return trimmed if trimmed.is_file() else Path(job.files.get("input", ""))


@app.get("/api/jobs/{job_id}/layout")
def get_layout(job_id: str):
    """What the layout editor draws: a frame of the video (mirrored like the burn when flip is on), the title card as
    rendered, the credit and one subtitle line, each with its saved position (null = default place)."""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        opts, src, folder = dict(job.options), _layout_input(job), _job_folder(job)
        vi_srt = Path(job.files.get("vi_srt", ""))
    if not src.is_file():
        raise HTTPException(status_code=404, detail="Job chưa có video để lấy khung hình.")
    frame = folder / "layout_frame.jpg"
    duration = float(probe_media(src)["format"]["duration"])
    at = duration * 0.3
    if not frame.is_file():
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{at:.2f}", "-i", str(src), "-frames:v", "1",
                        *(["-vf", "hflip"] if opts.get("flip") == "true" else []), "-q:v", "3", str(frame)],
                       check=True, stdin=subprocess.DEVNULL, timeout=60)
    from PIL import Image  # already a dependency of the title card
    with Image.open(frame) as im:
        w, h = im.size
    out = {"frame": f"/api/jobs/{job_id}/layout/frame.jpg?v={int(frame.stat().st_mtime)}", "width": w, "height": h,
           "title": None, "credit": None, "sub": None, "texts": _layout_args(opts).get("texts", [])}
    if _title_bar_on(opts):
        text = opts.get("title_vi") or opts.get("original_stem", "")
        png = render_title_bar(text, w, h, folder / "layout_title.png")
        with Image.open(png) as im:  # the card itself (its fill is ~60% opaque), without the soft shadow round it
            x0, y0, x1, y1 = im.getchannel("A").point(lambda a: 255 if a > 120 else 0).getbbox()
        out["title"] = {"png": f"/api/jobs/{job_id}/layout/title.png?v={int(png.stat().st_mtime)}",
                        "box": [x0 / w, y0 / h, x1 / w, y1 / h], "default": [0.5, TITLE_TOP],
                        "pos": _layout_args(opts).get("title_xy")}
    credit = _credit_args(opts)
    if credit:
        out["credit"] = {"text": credit["credit"], "corner": credit["credit_pos"], "style": credit["credit_style"],
                         "opacity": credit["credit_opacity"], "pos": _layout_args(opts).get("credit_xy"),
                         "below_title": out["title"] is not None}
    if vi_srt.is_file() and opts.get("export_mode") == "burn":
        blocks = parse_srt(vi_srt.read_text(encoding="utf-8"))
        line = next((b for b in blocks if srt_time_to_seconds(b.end) >= at), blocks[0] if blocks else None)
        if line:
            out["sub"] = {"text": line.text, "font_size": int(opts.get("subtitle_font_size", 22)),
                          "margin": _layout_args(opts).get("sub_margin"), "default": SUB_MARGIN_DEFAULT}
    return out


@app.get("/api/jobs/{job_id}/layout/{name}")
def layout_file(job_id: str, name: str):
    files = {"frame.jpg": ("layout_frame.jpg", "image/jpeg"), "title.png": ("layout_title.png", "image/png")}
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or name not in files:
            raise HTTPException(status_code=404, detail="Not found")
        path = _job_folder(job) / files[name][0]
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(path, media_type=files[name][1], headers={"Cache-Control": "no-cache"})


LAYOUT_TEXTS_MAX, LAYOUT_TEXT_CHARS = 5, 80


def _layout_texts(value) -> str:
    """Free text items from the layout editor, as stored in options: a JSON list of {text, x, y}, "" for none."""
    if not value:
        return ""
    if not isinstance(value, list) or len(value) > LAYOUT_TEXTS_MAX:
        raise HTTPException(status_code=400, detail=f"Tối đa {LAYOUT_TEXTS_MAX} dòng chữ.")
    items = []
    for item in value:
        text = " ".join(str(item.get("text", "")).split()) if isinstance(item, dict) else ""
        if not text or len(text) > LAYOUT_TEXT_CHARS:
            raise HTTPException(status_code=400, detail=f"Mỗi dòng chữ cần 1–{LAYOUT_TEXT_CHARS} ký tự.")
        x, y = (float(_fractions([item.get("x"), item.get("y")], 2).split(",")[i]) for i in (0, 1))
        items.append({"text": text, "x": x, "y": y})
    return json.dumps(items, ensure_ascii=False)


def _form_fractions(value: str, n: int) -> str:
    """A position from the add form ("x,y" or "m"; "" = default place), checked like the editor's JSON."""
    if not value.strip():
        return ""
    try:
        nums = [float(v) for v in value.split(",")]
    except ValueError:
        raise HTTPException(status_code=400, detail="Vị trí phải là số từ 0 đến 1.")
    return _fractions(nums[0] if n == 1 and len(nums) == 1 else nums, n)


def _fractions(value, n: int) -> str:
    """A position from the editor as stored in options: n numbers in 0..1, "" for null (= default place)."""
    if value is None:
        return ""
    nums = [value] if n == 1 else value
    if not isinstance(nums, list) or len(nums) != n or not all(isinstance(v, (int, float)) and 0 <= v <= 1 for v in nums):
        raise HTTPException(status_code=400, detail="Vị trí phải là số từ 0 đến 1.")
    return ",".join(f"{v:.4f}" for v in nums)


@app.post("/api/jobs/{job_id}/layout")
def save_layout(job_id: str, title: list | None = Body(None), credit: list | None = Body(None), sub: float | None = Body(None),
                texts: list | None = Body(None)):
    """Store the dragged positions; a finished job then renders its videos again (like rebuild)."""
    texts = texts if isinstance(texts, list) else None  # a direct call (tests) gets the Body default
    values = {"layout_title": _fractions(title, 2), "layout_credit": _fractions(credit, 2), "layout_sub": _fractions(sub, 1),
              "layout_texts": _layout_texts(texts)}
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if job.status in {"queued", "running"}:
            raise HTTPException(status_code=409, detail="Job đang chạy hoặc đang chờ; dừng nó trước khi chỉnh vị trí.")
        for key, value in values.items():
            if value:
                job.options[key] = value
            else:
                job.options.pop(key, None)
        rerender = job.status == "done"
        if not job.options.get("review_pending"):  # a paused or failed job may have its picture burned already
            _drop_outputs(job)
        if rerender:
            _requeue(job)
        job.updated_at = time.time()
    _save_jobs()
    if rerender:
        _enqueue_job(job_id)
    return {"ok": True, "status": "queued" if rerender else job.status}


def _time_seconds(value: str) -> float:
    """A _TIME_RE string (90, 1:30, 1:02:03.5) in seconds."""
    return sum(float(part) * 60 ** i for i, part in enumerate(reversed(value.split(":"))))


@app.post("/api/jobs/{job_id}/cut")
def cut_outputs(job_id: str, start: str = Body(""), end: str = Body("")):
    """Queue the removal of [start, end] from a finished job's output videos (in place; nothing else reruns).
    Empty start = from the beginning, empty end = to the end."""
    start, end = start.strip(), end.strip()
    if not (start or end) or any(t and not _TIME_RE.fullmatch(t) for t in (start, end)):
        raise HTTPException(status_code=400, detail="Nhập điểm cắt dạng 90, 1:30 hoặc 1:02:03.")
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if job.status != "done":
            raise HTTPException(status_code=409, detail="Chỉ cắt được video của job đã xong.")
        outputs = [Path(job.files[k]) for k in _OUTPUT_KINDS if Path(job.files.get(k, "")).is_file()]
    if not outputs:
        raise HTTPException(status_code=404, detail="Job không còn file video kết quả.")
    duration = float(probe_media(outputs[0])["format"]["duration"])
    start_sec, end_sec = _time_seconds(start or "0"), min(_time_seconds(end), duration) if end else duration
    if start_sec >= end_sec:
        raise HTTPException(status_code=400, detail=f"Đoạn cắt rỗng (video dài {duration:.0f} giây).")
    start, end = start if start_sec > 0 else "", end if end_sec < duration else ""  # "" = that end of the video
    if not (start or end):  # would replace the outputs with nothing
        raise HTTPException(status_code=400, detail="Đoạn cắt bỏ là cả video.")
    with JOBS_LOCK:
        if job.status != "done":
            raise HTTPException(status_code=409, detail="Chỉ cắt được video của job đã xong.")
        job.options.update(cut_start=start, cut_end=end, cut_pending="true")
        _requeue(job)
    _save_jobs()
    _enqueue_job(job_id)
    return {"ok": True, "status": "queued"}


@app.get("/api/jobs/{job_id}/download/{kind}")
def download(job_id: str, kind: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        path = Path(job.files.get(kind, ""))

    if not path.is_file():
        raise HTTPException(status_code=404, detail="File not ready")

    return FileResponse(path, filename=_download_name(job, kind, path))


def _file_stem(job: JobState, path: Path) -> str:
    """The video title as a file name: no folders, and short enough for the 255-byte limit with our suffixes added
    (a Japanese or Chinese character takes 3 bytes)."""
    stem = (job.options.get("original_stem") or path.stem).replace("/", "-")
    return stem.encode()[:200].decode(errors="ignore")


def _download_name(job: JobState, kind: str, path: Path) -> str:
    original_stem = _file_stem(job, path)
    download_names = {
        "output_burned_video": f"{original_stem}_vi_burned.mp4",
        "output_dubbed_video": f"{original_stem}_vi_dub.mp4",
        "output_video": f"{original_stem}_vi_soft.mp4",
        "vi_srt": f"{original_stem}_vi.srt",
        "original_srt": f"{original_stem}_original.srt",
        "audio": f"{original_stem}_audio.wav",
        "input": path.name,
    }
    return download_names.get(kind, path.name)


@app.post("/api/jobs/{job_id}/export/{kind}")
def export_file(job_id: str, kind: str):
    """Copy an output straight from the job dir to ~/Downloads/ViVidDubber-<today>/ (server and browser share this machine)."""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        path = Path(job.files.get(kind, ""))
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File not ready")
    return {"ok": True, "path": str(_export_output(job, kind, path)[0])}


def _export_output(job: JobState, kind: str, path: Path) -> tuple[Path, bool]:
    """Copy one output to ~/Downloads/ViVidDubber-<today>/. Returns (dest, copied). The same file name at the
    same size in any earlier ViVidDubber-<date> folder counts as exported, so a re-click only copies new videos.
    A re-rendered video replaces its own copy of today; another video with the same title gets the job id in its name."""
    downloads = Path.home() / "Downloads"
    name, size = Path(_download_name(job, kind, path)), path.stat().st_size
    own_name = f"{name.stem}_{job.id[:8]}{name.suffix}"
    for day_dir in sorted(downloads.glob("ViVidDubber-*")):
        for candidate in (day_dir / name, day_dir / own_name):
            if candidate.is_file() and candidate.stat().st_size == size:
                return candidate, False
    dest = downloads / f"ViVidDubber-{time.strftime('%Y-%m-%d')}" / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and job.options.get(f"exported_{kind}") != str(dest):
        dest = dest.with_name(own_name)
    dest.unlink(missing_ok=True)
    try:
        # Same disk: a hard link is instant and takes no extra space (copying a 9 GB livestream took minutes).
        # Safe because outputs are never rewritten in place: a re-render deletes them, a cut renames over them.
        os.link(path, dest)
    except OSError:  # another disk (EXDEV) or a filesystem without hard links
        try:
            shutil.copy2(path, dest)
        except OSError:  # disk full: no cut-off video in Downloads
            dest.unlink(missing_ok=True)
            raise
    with JOBS_LOCK:
        job.options[f"exported_{kind}"] = str(dest)
    return dest, True


def _youtube_subtitles(job_dir: Path, source_lang: str, duration: float) -> list[SubtitleBlock]:
    """The downloaded uploader subtitles as sentence cues, or [] when Whisper should run instead."""
    for yt_sub in sorted(job_dir.glob("yt_sub.*.srt"))[:1]:
        blocks = regroup_cues(parse_srt(yt_sub.read_text(encoding="utf-8", errors="replace")), source_lang)
        # Some uploads only caption the intro, a song or a "subscribe" card: the dub would be silent for the rest.
        if blocks and srt_time_to_seconds(blocks[-1].end) >= duration / 2:
            return blocks
    return []


def _credit_args(opts: dict) -> dict:
    """burn_subtitles kwargs for the "Cre: <name>" overlay; {} when it's off or there's no name."""
    name = opts.get("source_credit") or opts.get("source_channel", "")  # typed name wins over the YouTube channel
    if opts.get("show_source") != "true" or not name:
        return {}
    # .get defaults: jobs saved before these options existed keep the old look
    return {"credit": f"Cre: {name}", "credit_pos": opts.get("credit_position", "tl"), "credit_style": opts.get("credit_style", "outline"),
            "credit_font": opts.get("credit_font", "sans"), "credit_opacity": float(opts.get("credit_opacity", 1.0))}


def _vertical_args(opts: dict) -> dict:
    """burn_subtitles kwargs for the 9:16 frame with title bands; {} when it's off."""
    if opts.get("vertical") != "true":
        return {}
    return {"vertical": True, "vertical_crop": opts.get("vertical_layout") == "crop",  # fit (whole picture) by default
            "title_top": opts.get("title_top", ""), "title_bottom": opts.get("title_bottom", "")}


def _make_translator(opts: dict):
    provider = opts.get("translation_provider", "google")
    if provider == "envit5":
        return EnViT5Translator(device=opts.get("translate_device", "cpu"))
    if provider == "gemini":
        return GeminiTranslator()
    if provider == "claude":
        return ClaudeTranslator()
    if provider == "huggingface":
        return HuggingFaceTranslator(device=opts.get("translate_device", "cpu"))
    return GoogleTranslator()


def _title_bar_on(opts: dict) -> bool:
    return opts.get("title_bar") == "true" and opts.get("vertical") != "true" and opts.get("export_mode") == "burn"


def _title_bar_args(job_id: str, opts: dict) -> dict:
    """burn_subtitles kwarg for the title bar: the video title, translated once and kept in the job options
    (`title_vi`, which the subtitle editor can overwrite)."""
    if not _title_bar_on(opts):
        return {}
    if not opts.get("title_vi"):
        title = opts.get("original_stem", "")
        try:
            block = SubtitleBlock(1, "00:00:00,000", "00:00:01,000", title)
            out = _make_translator(opts).translate_blocks([block], source_lang=opts.get("source_lang", "en"),
                                                          target_lang=opts.get("target_lang", "vi"))
            title = (out[0].text.strip() if out else "") or title
        except Exception as exc:  # the bar then shows the original title; the burn itself must not fail over it
            _log(job_id, f"title bar: translation failed, keeping the original title ({exc})")
        opts["title_vi"] = title
        with JOBS_LOCK:  # only this key: `opts` is a copy from the job's start, without the *_device_used set since
            JOBS[job_id].options["title_vi"] = title
        _save_jobs()
    return {"title_bar": opts["title_vi"]}


def _run_job(job_id: str) -> None:
    with JOBS_LOCK:
        job = JOBS[job_id]
        input_path = Path(job.files["input"])
        opts = dict(job.options)

    job_dir = input_path.parent
    audio_path = job_dir / "audio.wav"
    original_srt = job_dir / "original.srt"
    vi_srt = job_dir / "vi.srt"
    output_video = job_dir / "output_vi_soft.mp4"
    output_dubbed_video = job_dir / "output_vi_dub.mp4"
    output_burned_video = job_dir / "output_vi_burned.mp4"
    burned_video_only = job_dir / "burned_video_only.mp4"

    _log(job_id, f"start: {input_path.name}")
    _log(job_id, "options: " + ", ".join(f"{k}={v}" for k, v in sorted(opts.items()) if v not in ("", None)))
    try:
        with JOBS_LOCK:
            JOBS[job_id].status = "running"  # pause_requested stays: a pause can come in just before this
            JOBS[job_id].current_output = ""  # left by an earlier run; may be a finished, hand-edited vi.srt

        if opts.get("cut_pending") == "true":  # POST /cut on a finished job: only its outputs change
            state = _begin_step(job_id, "Trimming outputs", 50)
            if state in ("pause", "cancel"):
                return _finish_control(job_id, state)
            outputs = [p for p in (output_video, output_dubbed_video, output_burned_video) if p.is_file()]
            _free_gpu()  # a resident VieNeu left NVENC no VRAM for a 1080p cut
            for path in outputs:
                remove_section(path, path.with_suffix(".cut.mp4"), _time_seconds(opts.get("cut_start") or "0"),
                               _time_seconds(opts["cut_end"]) if opts.get("cut_end") else None)
            # Swap only once every cut exists: a restart in between would cut an already-cut file again.
            for path in outputs:
                path.with_suffix(".cut.mp4").replace(path)
            with JOBS_LOCK:
                JOBS[job_id].options.pop("cut_pending", None)
            _set_step(job_id, "Done", 100)
            _mark_done(job_id)
            return

        video_url = opts.get("video_url", "")
        if video_url:
            state = _begin_step(job_id, "Downloading video", 10, input_path)
            if state is None:
                trimmed = opts.get("trim_start") or opts.get("trim_end")
                # Not with a trim or an uploaded .srt: their times are for the video as it is on YouTube.
                skip_sponsors = (opts.get("skip_sponsors") == "true" and not trimmed
                                 and opts.get("job_mode", "full") != "srt")
                # The uploader's own subtitles replace Whisper. Not on a cut (their times are for the whole
                # video), nor with sponsors removed (yt-dlp doesn't cut an external .srt).
                want_subs = (opts.get("job_mode", "full") == "full" and opts.get("has_srt") != "true"
                             and not trimmed and not skip_sponsors)
                source_lang = opts.get("source_lang", "en")
                input_path, source_title, source_channel = download_video(
                    video_url, job_dir, preferred_height=int(opts.get("video_height", 1080)),
                    sub_lang=source_lang if want_subs else "", skip_sponsors=skip_sponsors)
                _add_file(job_id, "input", input_path)
                blocks = _youtube_subtitles(job_dir, source_lang, float(probe_media(input_path)["format"]["duration"]))
                if blocks:
                    original_srt.write_text(write_srt(blocks), encoding="utf-8")
                    _add_file(job_id, "original_srt", original_srt)
                    opts["subtitle_source"] = "youtube"
                opts.update(original_stem=source_title, source_channel=source_channel)  # kept for a resumed job
                _set_job(job_id, options=dict(opts))
            elif state in ("pause", "cancel"):
                return _finish_control(job_id, state)

        if opts.get("trim_start") or opts.get("trim_end"):
            trimmed = job_dir / "trimmed.mp4"
            state = _begin_step(job_id, "Cutting video", 12, trimmed)
            if state is None:
                trim_video(input_path, job_dir / "trimmed.part.mp4", opts.get("trim_start", ""), opts.get("trim_end", ""))
                (job_dir / "trimmed.part.mp4").replace(trimmed)
            elif state in ("pause", "cancel"):
                return _finish_control(job_id, state)
            input_path = trimmed  # every later step works on the cut

        if opts.get("job_mode") == "transform":
            # Flip / credit / blur / trim only: no Whisper, no translation, no TTS, no SRT needed.
            flip = opts.get("flip") == "true"
            cover = float(opts.get("cover_bottom", 0))
            font_size = int(opts.get("subtitle_font_size", 22))
            credit = {**_credit_args(opts), **_vertical_args(opts), **_title_bar_args(job_id, opts), **_layout_args(opts)}  # every look kwarg past flip/cover
            state = _begin_step(job_id, "Transforming video", 80, output_burned_video)
            if state is None:
                burn_subtitles(input_path, None, output_burned_video, font_size=font_size, flip=flip, cover=cover, **credit)
                _add_file(job_id, "output_burned_video", output_burned_video)
            elif state in ("pause", "cancel"):
                return _finish_control(job_id, state)
            _set_step(job_id, "Done", 100)
            if _mark_done(job_id):
                _mark_video_done(opts.get("video_url", ""))
            return

        dub = opts.get("dub", "false") == "true"
        background_wav = job_dir / "background.wav"
        vocals_wav = job_dir / "vocals.wav"  # Demucs's vocals stem: Whisper's input when it exists
        has_srt = opts.get("job_mode") == "srt" or opts.get("has_srt") == "true"
        if (dub and opts.get("separate_vocals") == "true" and float(opts.get("background_volume", "0.15")) > 0
                and has_audio(input_path)):
            # Before Whisper / translation / VieNeu preload: the GPU is as empty as it gets in a job.
            state = _begin_step(job_id, "Separating vocals (Demucs)", 14, background_wav)
            if state is None:
                device = opts.get("separate_device", "cuda")
                if device == "cuda":
                    _free_gpu()
                stems_in, part = job_dir / "stems_in.wav", job_dir / "background.part.wav"
                extract_audio(input_path, stems_in, 44100, channels=2)  # htdemucs's own format
                used = separate_background(
                    stems_in, part, device=device, free_vram=_free_translators,
                    vocals_path=None if has_srt or original_srt.exists() else vocals_wav,  # only when Whisper runs
                )
                part.replace(background_wav)
                stems_in.unlink(missing_ok=True)
                with JOBS_LOCK:
                    JOBS[job_id].options["separate_device_used"] = used
            elif state in ("pause", "cancel"):
                return _finish_control(job_id, state)

        if has_srt:  # the user's own Vietnamese SRT: no Whisper, no translator
            original_blocks = parse_srt(vi_srt.read_text(encoding="utf-8"))
            subtitle_for_export = vi_srt
            _add_file(job_id, "vi_srt", vi_srt)
        else:
            # The WAV only feeds Whisper: with original.srt already there (YouTube's subtitles) skip it too.
            state = _begin_step(job_id, "Extracting audio", 15, original_srt if original_srt.exists() else audio_path)
            if state is None:
                extract_audio(vocals_wav if vocals_wav.exists() else input_path, audio_path)
                _add_file(job_id, "audio", audio_path)
            elif state in ("pause", "cancel"):
                return _finish_control(job_id, state)

            state = _begin_step(job_id, "Transcribing audio to SRT", 35, original_srt)
            if state is None:
                if opts.get("whisper_device") == "cuda":
                    _free_gpu()
                transcriber = FasterWhisperTranscriber(
                    model_name=opts["whisper_model"],
                    device=opts.get("whisper_device"),
                    compute_type=opts.get("whisper_compute_type") or None,
                    free_vram=_free_translators,
                )
                original_blocks = transcriber.transcribe_to_srt(
                    audio_path, original_srt, source_lang=opts.get("source_lang", "en"), vad_filter=not vocals_wav.exists(),
                )
                vocals_wav.unlink(missing_ok=True)
                if transcriber.device != opts.get("whisper_device"):
                    print(f"[Whisper Warning] job {job_id}: fell back to {transcriber.device} (likely out of VRAM)")
                with JOBS_LOCK:
                    JOBS[job_id].options["whisper_device_used"] = transcriber.device
                _add_file(job_id, "original_srt", original_srt)
            elif state in ("pause", "cancel"):
                return _finish_control(job_id, state)
            else:
                original_blocks = parse_srt(original_srt.read_text(encoding="utf-8"))
        if not original_blocks:  # every later step needs at least one cue (an empty SRT breaks the ffmpeg mux)
            raise RuntimeError("Whisper không nhận ra lời nói nào trong video (hoặc file SRT rỗng).")

        # Stop after translation so the user can fix vi.srt (POST /subtitles or [resume] continues).
        review = (opts.get("review_srt") == "true" and opts.get("reviewed") != "true"
                  and not has_srt and opts.get("translate", "true") == "true")
        tts_preload, preload_phases = None, {}
        DUB_PHASES.clear()  # a resumed job that skips the dub step must not log the previous job's phases
        if dub and opts.get("tts_provider", "edge") == "vieneu" and not output_dubbed_video.exists() and not review:
            # Model load + clone-ref encode + warm-up is ~13s per job (_free_gpu drops VieNeu before Whisper);
            # do it now, while translation runs, instead of inside the dub step.
            preload_engine = VieNeuTTS(
                default_voice=opts.get("tts_voice") or "Minh Quân",
                ref_audio=opts.get("tts_ref_audio") or None,
                device=opts.get("tts_device", "cpu"),
            )

            def _preload_tts() -> None:
                t = time.time()
                try:
                    preload_engine.preload()
                except Exception as exc:  # the dub step loads it again and reports the real error
                    print(f"[VieNeu Warning] preload failed: {exc}")
                    preload_phases["preload_error"] = str(exc)[:200]
                preload_phases["preload_sec"] = round(time.time() - t, 1)

            try:
                preload_engine.import_backend()
            except Exception as exc:  # e.g. vieneu not installed: the dub step reports it
                print(f"[VieNeu Warning] backend import failed: {exc}")
            tts_preload = threading.Thread(target=_preload_tts, daemon=True)
            tts_preload.start()

        if not has_srt:
            subtitle_for_export = original_srt
            if opts.get("translate", "true") == "true" and original_blocks:
                state = _begin_step(job_id, "Translating subtitles to Vietnamese", 65, vi_srt)
                if state is None:
                    translator = _make_translator(opts)
                    translator.partial = job_dir / "vi.partial.json"
                    vi_blocks = translator.translate_blocks(
                        original_blocks, source_lang=opts.get("source_lang", "en"), target_lang=opts["target_lang"]
                    )
                    if translator.warnings:
                        _set_job(job_id, translation_warnings=list(translator.warnings))
                    vi_srt.write_text(write_srt(vi_blocks), encoding="utf-8")
                    translator.partial.unlink(missing_ok=True)
                    subtitle_for_export = vi_srt
                    _add_file(job_id, "vi_srt", vi_srt)
                elif state in ("pause", "cancel"):
                    return _finish_control(job_id, state)
                else:
                    subtitle_for_export = vi_srt
                if review:
                    _title_bar_args(job_id, opts)  # translate the title now, so the editor shows it next to the lines
                    _set_step(job_id, "Review subtitles", 70)
                    with JOBS_LOCK:
                        JOBS[job_id].status = "paused"
                        JOBS[job_id].options["review_pending"] = "true"
                    _save_jobs()
                    return

        # Translation/dub work on whole sentences; only the on-screen subtitles get cut short.
        display_srt = job_dir / "display.srt"
        display_srt.write_text(
            write_srt(split_for_display(
                parse_srt(subtitle_for_export.read_text(encoding="utf-8")),
                int(os.environ.get("SUBTITLE_MAX_CHARS", "80")),
            )),
            encoding="utf-8",
        )

        burn = opts.get("export_mode") == "burn"
        font_size = int(opts.get("subtitle_font_size", 22))
        flip = opts.get("flip") == "true"
        cover = float(opts.get("cover_bottom", 0))
        credit = {**_credit_args(opts), **_vertical_args(opts), **_title_bar_args(job_id, opts), **_layout_args(opts)}  # every look kwarg past flip/cover
        burn_thread, burn_errors = None, []
        if old_burn := _BURNS.pop(job_id, None):  # left running when this job was paused or failed
            old_burn.join()
        if opts.pop("picture_stale", None):  # the subtitles or positions changed since that picture was burned
            burned_video_only.unlink(missing_ok=True)
            with JOBS_LOCK:
                JOBS[job_id].options.pop("picture_stale", None)
        if burn and dub and not output_burned_video.exists() and not burned_video_only.exists():
            # The burn doesn't need the dub audio: encode the picture now, in parallel with TTS, and
            # stream-copy the dub audio in afterwards. Hides most of the burn time behind the dub step.
            def _burn_video_only() -> None:
                try:
                    burn_subtitles(input_path, display_srt, burned_video_only, font_size=font_size, flip=flip, cover=cover, **credit, keep_audio=False)
                except Exception as exc:
                    burn_errors.append(exc)

            burn_thread = _BURNS[job_id] = threading.Thread(target=_burn_video_only, daemon=True)
            burn_thread.start()

        state = _begin_step(job_id, "Muxing soft subtitles", 80, output_video)
        if state is None:
            mux_soft_subtitles(input_path, display_srt, output_video)
            _add_file(job_id, "output_video", output_video)
        elif state in ("pause", "cancel"):
            return _finish_control(job_id, state)

        if dub and subtitle_for_export.exists():
            tts_label = "VieNeu-TTS" if opts.get("tts_provider", "edge") == "vieneu" else "Edge-TTS"
            state = _begin_step(job_id, f"Generating Vietnamese voice-over ({tts_label})", 90, output_dubbed_video)
            if state is None:
                if tts_preload is not None:
                    t = time.time()
                    tts_preload.join()
                    preload_phases["preload_wait_sec"] = round(time.time() - t, 1)
                dub_blocks = parse_srt(subtitle_for_export.read_text(encoding="utf-8"))
                bg_vol = float(opts.get("background_volume", "0.15"))
                vc_vol = float(opts.get("voice_volume", "1.0"))
                create_vietnamese_dub(
                    output_video, dub_blocks, job_dir, output_dubbed_video,
                    voice=opts.get("tts_voice", "vi-VN-HoaiMyNeural"),
                    background_volume=bg_vol, voice_volume=vc_vol,
                    background_audio=background_wav if background_wav.exists() else None,
                    music_audio=Path(opts["music_audio"]) if opts.get("music_audio") else None,
                    music_volume=float(opts.get("music_volume", "0")),
                    tts_provider=opts.get("tts_provider", "edge"),
                    ref_audio=opts.get("tts_ref_audio") or None,
                    tts_device=opts.get("tts_device", "cpu"),
                )
                _add_file(job_id, "output_dubbed_video", output_dubbed_video)
            elif state in ("pause", "cancel"):
                return _finish_control(job_id, state)

        if burn:
            state = _begin_step(job_id, "Burning subtitles into video", 96, output_burned_video)
            if state is None:
                if dub and output_dubbed_video.exists():
                    if burn_thread is not None:
                        burn_thread.join()
                        _BURNS.pop(job_id, None)
                        if burn_errors:
                            raise burn_errors[0]
                    if not burned_video_only.exists():  # resumed job: the background burn never ran
                        burn_subtitles(input_path, display_srt, burned_video_only, font_size=font_size, flip=flip, cover=cover, **credit, keep_audio=False)
                    replace_audio(burned_video_only, output_dubbed_video, output_burned_video)
                    burned_video_only.unlink(missing_ok=True)
                else:
                    burn_subtitles(input_path, display_srt, output_burned_video, font_size=font_size, flip=flip, cover=cover, **credit)
                _add_file(job_id, "output_burned_video", output_burned_video)
            elif state in ("pause", "cancel"):
                return _finish_control(job_id, state)

        # Close the last step's timing first, or stats would miss it (e.g. the burn step).
        _set_step(job_id, "Done", 100)
        if dub and opts.get("redub") != "true":  # a re-render after a subtitle edit is mostly cache hits
            _log_dub_stats(job_id, input_path, {**preload_phases, **DUB_PHASES})
        if not _mark_done(job_id):
            return
        with JOBS_LOCK:
            job = JOBS[job_id]
            total, files, warnings = sum(job.step_timings.values()), dict(job.files), len(job.translation_warnings)
        _log(job_id, f"■ done in {total:.1f}s" + (f", {warnings} untranslated line(s)" if warnings else ""))
        for kind, path in files.items():
            if kind != "input" and Path(path).is_file():
                _log(job_id, f"  {kind}: {path} ({Path(path).stat().st_size / 2**20:.1f} MB)")
        _mark_video_done(opts.get("video_url", ""))
    except Exception as exc:
        error = _ANSI_RE.sub("", str(exc))
        with JOBS_LOCK:
            failed_step, partial = JOBS[job_id].step, JOBS[job_id].current_output
        if partial:
            Path(partial).unlink(missing_ok=True)  # half-written: a retry would take it as done
        _set_job(job_id, status="error", step="Failed", error=error)
        _log(job_id, f"✗ failed at {failed_step}: {error}")
        traceback.print_exc()
        if "not a bot" in error:
            _hold_youtube_jobs()


def _hold_youtube_jobs() -> None:
    """YouTube blocked this IP: every later download would fail the same way within seconds and burn
    through the queue. Fail the waiting YouTube jobs now instead; /api/jobs/retry-errors re-queues them."""
    with JOBS_LOCK:
        youtube = {jid for jid, j in JOBS.items() if YT_ID_RE.search(j.options.get("video_url", ""))}
    with QUEUE_LOCK:
        held = [jid for jid in QUEUE_PENDING if jid in youtube]
        QUEUE_PENDING[:] = [jid for jid in QUEUE_PENDING if jid not in youtube]
    for jid in held:
        _set_job(jid, status="error", step="Failed", error=(
            "Chưa chạy: YouTube đòi đăng nhập (chống bot). Đợi vài tiếng hoặc đặt YTDLP_COOKIES "
            "(README › FAQ), rồi bấm chạy lại job lỗi."))


def _free_translators() -> bool:
    """Drop the resident translation model (~1.2 GB) so Whisper can retry on GPU: on a 4 GB card a big
    Whisper (e.g. medium float16) doesn't fit next to it, and the CPU fallback is ~5x slower than the
    ~11s it takes to reload the translator. Returns False if there was nothing to free."""
    freed = False
    for cls in (HuggingFaceTranslator, EnViT5Translator):
        with cls._lock:
            freed |= cls._model is not None
            cls._model = cls._tokenizer = cls._key = None
    if freed:
        gc.collect()
        try:
            import torch
            torch.cuda.empty_cache()
        except Exception:
            pass
    return freed


def _free_gpu() -> None:
    """Hand VRAM back before Whisper: CTranslate2 can't reuse PyTorch's cache, so a resident VieNeu
    singleton plus torch's cached blocks from the last job push Whisper into a silent CPU fallback."""
    # ponytail: VieNeu reloads once per job (a few seconds); keep it resident only on GPUs with VRAM to spare
    VieNeuTTS._instance = None
    VieNeuTTS._device = None
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def _finish_control(job_id: str, state: str) -> None:
    if state == "cancel":
        _delete_job(job_id)
    # paused: leave job in JOBS with status=paused for later resume


def _gpu_name() -> str:
    try:
        import torch
        if torch.cuda.is_available():
            return torch.cuda.get_device_name(0)
    except Exception:
        pass
    return "cpu"


def _log_dub_stats(job_id: str, input_path: Path, dub_phases: dict | None = None) -> None:
    """Append video duration vs. total dub time for this GPU config to jobs/stats.json."""
    try:
        video_duration = float(probe_media(input_path)["format"]["duration"])
    except Exception:
        video_duration = None
    with JOBS_LOCK:
        job = JOBS[job_id]
        dub_elapsed = next(
            (v for k, v in job.step_timings.items() if k.startswith("Generating Vietnamese voice-over")), None
        )
        row = {
            "job_id": job_id,
            "timestamp": round(time.time(), 1),
            "video_duration_sec": video_duration,
            "dub_elapsed_sec": dub_elapsed,
            "total_elapsed_sec": round(sum(job.step_timings.values()), 1),
            "gpu": _gpu_name(),
            "whisper_device": job.options.get("whisper_device"),
            "whisper_device_used": job.options.get("whisper_device_used"),
            "subtitle_source": job.options.get("subtitle_source", "whisper"),  # "youtube": Whisper never ran
            "translate_device": job.options.get("translate_device"),
            "translation_provider": job.options.get("translation_provider"),
            "tts_provider": job.options.get("tts_provider", "edge"),
            "tts_device": job.options.get("tts_device"),
            "separate_vocals": job.options.get("separate_vocals", "false"),
            "separate_device_used": job.options.get("separate_device_used"),
            "dub_phases": dub_phases or {},
        }
        rows = _read_stats_file(_STATS_FILE)
        rows.append(row)
        _write_json(_STATS_FILE, rows, indent=2)


def _read_stats_file(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:  # cut off by a power loss: start over, keep the old file; the finished video matters more
        path.replace(path.with_suffix(".damaged.json"))
        return []


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()

    import logging
    import uvicorn
    # The UI polls /api/queue every 1.5 s; its 200s would bury the job log. Errors still show.
    logging.getLogger("uvicorn.access").addFilter(
        lambda r: not (len(r.args) >= 5 and r.args[2] == "/api/queue" and r.args[4] == 200))
    print(f"Vietnamese Video Dubber: http://{args.host}:{args.port}")
    # Without a timeout, one stalled download blocks Ctrl+C forever.
    uvicorn.run(app, host=args.host, port=args.port, timeout_graceful_shutdown=5)
    # Ctrl+C: the worker thread may be mid-CUDA, and torch's atexit finalizers then hang or abort
    # ("terminate called without an active exception"). Every job change is already in jobs.json and a
    # half-done step reruns on the next start, so skip interpreter teardown.
    print("Stopped. The queue is saved in jobs/jobs.json.", flush=True)
    os._exit(0)


if __name__ == "__main__":
    main()
