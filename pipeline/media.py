from __future__ import annotations

from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.parse
import urllib.request

from .subtitle import cut_blocks, parse_srt, write_srt
from .title_bar import CARD_BOTTOM, TITLE_TOP, render_title_bar


class MediaToolError(RuntimeError):
    pass


def _channel(info: dict) -> str:
    return info.get("channel") or info.get("uploader") or ""


def _ydl_common_opts() -> dict:
    """Without a JS runtime yt-dlp can't solve YouTube's challenges and falls back to clients that get
    "Sign in to confirm you're not a bot"; the solver script ships in yt-dlp-ejs, deno or node runs it.
    Cookies (YTDLP_COOKIES=cookies.txt, YTDLP_COOKIES_FROM_BROWSER=firefox|chrome|...) are the extra lever."""
    opts = {"js_runtimes": {"deno": {}, "node": {}}}
    if browser := os.environ.get("YTDLP_COOKIES_FROM_BROWSER"):
        opts["cookiesfrombrowser"] = (browser,)
    if path := os.environ.get("YTDLP_COOKIES"):
        opts["cookiefile"] = path
    return opts


YT_ID_RE = re.compile(r"(?:[?&]v=|/shorts/|/live/|youtu\.be/)([\w-]{11})")
BILI_ID_RE = re.compile(r"bilibili\.com/(?:[\w-]+/)?video/(BV[0-9A-Za-z]{10})")


def canonical_url(url: str) -> str:
    """yt-dlp only knows www.bilibili.com/video/BV…: a locale path (/zh-Hans/video/…) or m.bilibili.com
    falls through to the generic extractor, which fails with "extracted extension ('html') is unusual"."""
    m = BILI_ID_RE.search(url)
    if not m:
        return url
    part = re.search(r"[?&]p=(\d+)", url)
    return f"https://www.bilibili.com/video/{m.group(1)}" + (f"?p={part.group(1)}" if part else "")


def resolve_video_urls(url: str) -> list[tuple[str, str, str]]:
    """Expand a YouTube link into (url, title, channel) per video (single video → one item)."""
    url = canonical_url(url)
    if YT_ID_RE.search(url) and "list=" not in url:
        # oEmbed: title + channel without a full yt-dlp extraction, which hits the bot check when the IP is throttled.
        query = urllib.parse.urlencode({"url": url, "format": "json"})
        with urllib.request.urlopen(f"https://www.youtube.com/oembed?{query}", timeout=15) as resp:
            data = json.load(resp)
        return [(url, data.get("title") or "Untitled", data.get("author_name") or "")]
    import yt_dlp

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "force_generic_extractor": False,
        **_ydl_common_opts(),
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("_type") == "playlist":
        items = []

        def walk(playlist: dict) -> None:
            for entry in playlist.get("entries") or []:
                if not entry:
                    continue
                if entry.get("_type") == "playlist":  # a bare channel link nests its tabs (Videos, Live, Shorts)
                    walk(entry)
                elif entry.get("url"):
                    # Bilibili multi-part entries come without a title: "<video title> p<n>"
                    title = entry.get("title") or f"{info.get('title') or 'Untitled'} p{len(items) + 1}"
                    items.append((entry["url"], title, _channel(entry) or _channel(info)))

        walk(info)
        if not items:
            items = [(url, info.get("title") or "Untitled", _channel(info))]
        return items
    return [(url, info.get("title") or "Untitled", _channel(info))]


def _resync_audio(path: Path) -> None:
    """Rebuild the sound on its own timestamps. A stream-copied sponsor cut leaves the sponsor's last seconds of
    audio squeezed onto the join: decoded, they play in full and push everything after the cut late."""
    fixed = path.with_name("resynced.mp4")
    run_command(["ffmpeg", "-y", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy",
                 "-af", "aresample=async=1:first_pts=0", "-c:a", "aac", "-b:a", "192k", str(fixed)])
    os.replace(fixed, path)


SPONSOR_PPS = [
    {"key": "SponsorBlock", "categories": ["sponsor"]},
    {"key": "ModifyChapters", "remove_sponsor_segments": ["sponsor"]},
]


def download_video(url: str, job_dir: Path, preferred_height: int = 1080, sub_lang: str = "",
                   skip_sponsors: bool = False) -> tuple[Path, str, str]:
    """Download a single YouTube video via yt-dlp. Returns (input_path, title, channel).

    With `sub_lang`, the uploader's own subtitles in that language (never YouTube's auto captions: no
    punctuation, worse than Whisper) are saved next to it as `yt_sub.<lang>.srt` when the video has them.
    `skip_sponsors` cuts the SponsorBlock "sponsor" segments out of the file (YouTube only; external
    subtitles are not cut, so the caller must not ask for both)."""
    import yt_dlp

    url = canonical_url(url)  # also fixes jobs queued with a /zh-Hans/ or m.bilibili.com link

    ydl_opts = {
        "outtmpl": str(job_dir / "input.%(ext)s"),
        # Prefer H.264: soft-sub outputs stream-copy the video, and many players show AV1/VP9 as black.
        "format": (
            f"bv*[height<={preferred_height}][vcodec^=avc1]+ba[ext=m4a]/"
            f"bv*[height<={preferred_height}]+ba/b[height<={preferred_height}]/bv*+ba/b"
        ),
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        # A pause before each download: a back-to-back channel batch is what trips the bot check.
        "sleep_interval": 5,
        "max_sleep_interval": 15,
        **_ydl_common_opts(),
        "postprocessors": list(SPONSOR_PPS) if skip_sponsors else [],
    }
    if sub_lang:
        ydl_opts.update(
            writesubtitles=True,
            subtitleslangs=[f"{sub_lang}.*"],  # en, en-US, en-GB, ...
            # Own name: an `input.en.srt` would sort before input.mp4 in the glob below.
            outtmpl={"default": ydl_opts["outtmpl"], "subtitle": str(job_dir / "yt_sub.%(ext)s")},
        )
        ydl_opts["postprocessors"].append({"key": "FFmpegSubtitlesConvertor", "format": "srt"})
    for attempt in range(4):
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
            break
        except yt_dlp.utils.DownloadError as exc:
            if "SponsorBlock" in str(exc) and skip_sponsors:
                # SponsorBlock API down: keep the sponsor rather than lose the job (the file is already
                # downloaded, so the retry only reruns the postprocessors).
                ydl_opts["postprocessors"] = [p for p in ydl_opts["postprocessors"] if p not in SPONSOR_PPS]
                skip_sponsors = False
                continue
            if ydl_opts.get("writesubtitles") and any(m in str(exc) for m in ("subtitles", "Postprocessing")):
                # A failed subtitle fetch (429 is common) or SRT conversion aborts the whole download:
                # go on without, Whisper covers it.
                ydl_opts.update(writesubtitles=False, postprocessors=[p for p in ydl_opts["postprocessors"] if p in SPONSOR_PPS])
                continue
            # YouTube now and then answers 403 for a stream URL; a fresh extraction gets a working one.
            if "403" not in str(exc) or attempt >= 2:
                raise
    video = (info.get("entries") or [info])[0]
    title = video.get("title") or "video"
    # Not yt-dlp's leftovers: an interrupted earlier run leaves `input.f299.mp4.part-Frag…`, which sorts first.
    files = sorted(p for p in job_dir.glob("input.*") if p.suffix not in (".part", ".ytdl"))
    if not files:
        raise MediaToolError(f"No video downloaded from {url}")
    if skip_sponsors and has_audio(files[0]):
        _resync_audio(files[0])
    return files[0], title, _channel(video)


def require_tool(tool_name: str) -> None:
    if shutil.which(tool_name) is None:
        raise MediaToolError(f"Required binary '{tool_name}' was not found in PATH.")


def run_command(cmd: list[str], timeout: int | None = 1800, env: dict | None = None) -> subprocess.CompletedProcess[str]:
    # stdin=DEVNULL: an inherited terminal stdin lets ffmpeg get stopped by SIGTTIN mid-run (silent hang);
    # the default timeout turns any other hang into a job error instead of a job stuck forever.
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)
    if result.returncode != 0:
        raise MediaToolError(
            f"Command failed with exit code {result.returncode}:\n"
            f"Command: {' '.join(cmd)}\n"
            f"Stderr: {result.stderr.strip()}"
        )
    return result


def probe_media(video_path: Path) -> dict:
    require_tool("ffprobe")
    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    result = run_command(cmd)
    return json.loads(result.stdout)


def has_audio(path: Path) -> bool:
    return any(s.get("codec_type") == "audio" for s in probe_media(path).get("streams", []))


def fits_mp4(video_path: Path) -> bool:
    """Whether picture and sound can be copied into an MP4 (VP8 can't): tries it on the first second."""
    test = video_path.with_name("mp4_check.mp4")
    try:
        run_command(["ffmpeg", "-y", "-i", str(video_path), "-t", "1", "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", str(test)])
        return True
    except MediaToolError:
        return False
    finally:
        test.unlink(missing_ok=True)


def extract_audio(video_path: Path, output_audio_path: Path, sample_rate: int = 16000, channels: int = 1) -> Path:
    require_tool("ffmpeg")
    output_audio_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-i", str(video_path),
        "-vn",
        # A WAV has no timestamps: sound that starts late or overlaps itself would shift every subtitle.
        "-af", "aresample=async=1:first_pts=0",
        "-ac", str(channels),
        "-ar", str(sample_rate),
        "-c:a", "pcm_s16le",
        str(output_audio_path),
    ]
    run_command(cmd)
    return output_audio_path


def mux_soft_subtitles(video_path: Path, srt_path: Path, output_path: Path) -> Path:
    require_tool("ffmpeg")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-i", str(video_path),
        "-i", str(srt_path),
        # Explicit: ffmpeg's own pick is the input's subtitle track (an MKV with English subs), not ours.
        "-map", "0:v:0", "-map", "0:a:0?", "-map", "1:s:0",
        "-c", "copy",
        "-c:s", "mov_text",
        "-metadata:s:s:0", "language=vie",
        "-metadata:s:s:0", "title=Tiếng Việt",
        str(output_path),
    ]
    run_command(cmd)
    return output_path


_NVENC_ARGS = ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "27", "-b:v", "0"]
_X264_ARGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
_NVIDIA_LIBS = ("libcuda.so.1", "libnvidia-encode.so.1", "libnvcuvid.so.1")
_DRIVER_DIRS = ("/run/opengl-driver/lib", "/usr/lib/x86_64-linux-gnu", "/lib/x86_64-linux-gnu", "/usr/lib64")


def _driver_lib_env() -> dict | None:
    """Env that lets a Nix-built ffmpeg see the host NVIDIA driver. Adding the whole system lib dir to
    LD_LIBRARY_PATH clashes with Nix's glibc, so only the three driver libs get symlinked into a shim dir."""
    lib_dir = next((d for d in _DRIVER_DIRS if all(Path(d, n).exists() for n in _NVIDIA_LIBS)), None)
    if lib_dir is None:
        return None
    shim = Path(tempfile.gettempdir()) / "vivid-nvenc-libs"
    try:
        shim.mkdir(exist_ok=True)
        for name in _NVIDIA_LIBS:
            link = shim / name
            link.unlink(missing_ok=True)
            link.symlink_to(Path(lib_dir, name))
    except OSError:
        return None
    return {**os.environ, "LD_LIBRARY_PATH": os.pathsep.join(filter(None, [str(shim), os.environ.get("LD_LIBRARY_PATH")]))}


@lru_cache(maxsize=1)
def _video_encoder() -> tuple[list[str], dict | None]:
    """(codec args, env) for burn-in: NVENC when a test encode actually opens it (~2x faster than x264
    on an RTX 3050, CPU stays free for TTS), else libx264. Override with BURN_ENCODER=libx264."""
    if shutil.which("ffmpeg") and os.environ.get("BURN_ENCODER", "nvenc") == "nvenc":
        probe = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=256x256:d=0.1", *_NVENC_ARGS, "-f", "null", "-"]
        for env in (None, _driver_lib_env()):
            try:
                if subprocess.run(probe, env=env, capture_output=True, timeout=30, stdin=subprocess.DEVNULL).returncode == 0:
                    return _NVENC_ARGS, env
            except (OSError, subprocess.TimeoutExpired):
                pass
    return _X264_ARGS, None


def _run_encode(pre: list[str], post: list[str]) -> None:
    """ffmpeg `pre + video codec + post`. NVENC passes the 256x256 probe but can still fail on the real
    frame size when the resident models fill the VRAM ("CreateInputBuffer failed: out of memory" at
    1080p with 3.5 of 4 GB used), so a failed NVENC run is repeated once with libx264."""
    codec_args, env = _video_encoder()
    try:
        run_command([*pre, *codec_args, *post], timeout=7200, env=env)
    except MediaToolError:
        if codec_args is not _NVENC_ARGS:
            raise
        run_command([*pre, *_X264_ARGS, *post], timeout=7200)


def _filter_path(path: Path) -> str:
    """A file path quoted for an ffmpeg filter option (Windows backslashes, ':' and "'" escaped). ffmpeg unquotes
    twice, the graph then the option, and nothing can be escaped inside '…': a quote has to close it and reopen."""
    option = str(path).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    return "'" + option.replace("'", "'\\''") + "'"


# "Cre:" overlay looks: position -> drawtext x/y, style -> colour/border args ({a} = opacity 0-1), font -> fontconfig pattern.
CREDIT_POSITIONS = {
    "tl": "x=w*0.025:y=h*0.035", "tr": "x=w-tw-w*0.025:y=h*0.035",
    "bl": "x=w*0.025:y=h-th-h*0.035", "br": "x=w-tw-w*0.025:y=h-th-h*0.035",
}
CREDIT_STYLES = {
    "outline": "fontcolor=white@{a}:borderw=2:bordercolor=black@{a}",
    "shadow": "fontcolor=white@{a}:shadowcolor=black@{a}:shadowx=2:shadowy=2",
    # watermark: no border, a thin dark shadow under faint white reads as text pressed into the picture
    "emboss": "fontcolor=white@{a}:shadowcolor=black@{a}:shadowx=1:shadowy=1",
    "box": "fontcolor=white@{a}:box=1:boxcolor=black@{a}:boxborderw=6",
}
CREDIT_FONTS = {"sans": "Sans", "serif": "Serif", "mono": "Monospace"}  # bold/italic patterns ("Sans:bold") don't survive drawtext option escaping


def _credit_filter(credit_file: Path, position: str, style: str, font: str, opacity: float, top: float = 0.035,
                   xy: tuple[float, float] | None = None) -> str:
    """`top`: y of a top-corner credit as a fraction of the height (pushed below the title card when there is one);
    `xy`: a dragged top-left (fractions), which replaces the corner."""
    a = max(0.1, min(1.0, opacity))
    if style == "emboss":
        a *= 0.5  # watermark: half of the chosen opacity
    look = CREDIT_STYLES.get(style, CREDIT_STYLES["outline"]).format(a=f"{a:.2f}")
    place = (f"x=w*{xy[0]:.4f}:y=h*{xy[1]:.4f}" if xy
             else CREDIT_POSITIONS.get(position, CREDIT_POSITIONS["tl"]).replace("y=h*0.035", f"y=h*{top:.4f}"))
    return (f"drawtext=textfile={_filter_path(credit_file)}:expansion=none:font={CREDIT_FONTS.get(font, 'Sans')}"
            f":fontsize=h*0.035:{look}:{place}")


# Vertical (Reels/Shorts) layout on a 1080x1920 canvas: two title bands, the picture in the 1080x1350 space between
# them, either whole on a blurred copy of itself (default) or centre-cropped to 4:5 to fill that space.
VERTICAL_W, VERTICAL_H, VERTICAL_PIC_H, VERTICAL_BAND = 1080, 1920, 1350, 285
VERTICAL_BAND_COLOR = "0x7287fd"
TITLE_MAX_CHARS = 40
TEXT_PX = 0.04  # free text from the layout editor: its height as a fraction of the picture


@lru_cache(maxsize=1)
def _bold_font_file() -> str:
    """A bold sans TTF for the title bands ("" if fontconfig has none): `font=Sans:bold` doesn't survive drawtext escaping."""
    try:
        return subprocess.run(["fc-match", "-f", "%{file}", "Sans:bold"], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def _display_size(video_path: Path) -> tuple[int, int]:
    """Width, height as played: ffmpeg auto-rotates phone videos tagged 90/270 degrees before any filter runs."""
    video = next(s for s in probe_media(video_path)["streams"] if s.get("codec_type") == "video")
    rotation = int(float(video.get("tags", {}).get("rotate", 0)))
    for data in video.get("side_data_list", []):
        rotation = int(float(data.get("rotation", rotation)))
    w, h = int(video["width"]), int(video["height"])
    return (h, w) if abs(rotation) % 180 == 90 else (w, h)


def _title_filter(title_file: Path, text: str, y_centre: int) -> str:
    """drawtext centring `text` (read from `title_file`) on y_centre; drawtext can't wrap, so long titles get a smaller font."""
    font_file = _bold_font_file()
    font = f"fontfile={_filter_path(Path(font_file))}" if font_file else "font=Sans"
    size = min(80, int(1500 / max(len(text), 1)))  # ~0.7 em per bold capital: keeps a 40-char title inside ~1000 px
    return (f"drawtext=textfile={_filter_path(title_file)}:expansion=none:{font}:fontsize={size}:fontcolor=white"
            f":borderw=3:bordercolor=black:x=(w-text_w)/2:y={y_centre}-text_h/2")


def burn_subtitles(video_path: Path, srt_path: Path | None, output_path: Path, font_size: int = 22, keep_audio: bool = True, flip: bool = False,
                   cover: float = 0.0, credit: str = "", credit_pos: str = "tl", credit_style: str = "outline",
                   credit_font: str = "sans", credit_opacity: float = 1.0, vertical: bool = False, vertical_crop: bool = False,
                   title_top: str = "", title_bottom: str = "", title_bar: str = "", title_xy: tuple[float, float] | None = None,
                   credit_xy: tuple[float, float] | None = None, sub_margin: float | None = None,
                   texts: list[dict] | None = None) -> Path:
    """Burn subtitles / flip / blur / credit into the picture. `srt_path=None` skips the subtitles
    filter so a flip-only or credit-only job needs no SRT and no transcription. `vertical` puts the picture
    (subs and credit included) in a 9:16 frame with `title_top` / `title_bottom` in the bands around it: whole, on
    a blurred copy of itself, or with `vertical_crop` cut to 4:5 so it fills the space between the bands.
    `title_bar` overlays that text in the title card of `pipeline/title_bar.py` on top of the picture (not with `vertical`);
    a credit in a top corner then moves down below the card. Positions dragged in the layout editor, as fractions of the
    picture: `title_xy` = the card's centre x and top y, `credit_xy` = the credit's top-left, `sub_margin` = the gap
    under the subtitles (libass MarginV, in 1/288 of the height). `texts`: free text the user added there, each
    {"text", "x", "y"} with x/y its top-left, drawn white with a black outline at 4% of the picture height."""
    require_tool("ffmpeg")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    font_size = max(8, min(72, font_size))
    credit_file = output_path.parent / "source_credit.txt"
    if credit:
        # Read from a file with expansion off: channel names carry ':', quotes and '%' that drawtext would parse.
        credit_file.write_text(credit, encoding="utf-8")
    # Write to a unique temp name: a resumed job may burn the same output while a background burn is still running.
    part = output_path.with_name(f"{output_path.stem}.{os.getpid()}-{threading.get_ident()}.part{output_path.suffix}")
    # hflip first so the subs stay readable; `cover` blurs the bottom band (the source's own hardsubs) under ours.
    vf = ("hflip," if flip else "")
    if cover > 0:
        vf += f"split[v][b];[b]crop=iw:ih*{cover:.2f}:0:ih*{1 - cover:.2f},gblur=sigma=40[bl];[v][bl]overlay=0:H-h,"
    if title_bar.strip() and not vertical:
        png = render_title_bar(title_bar.strip(), *_display_size(video_path), output_path.parent / "title_bar.png")
        # the PNG is the frame's width with the card centred at its default top: shift it to the dragged place
        ox, oy = (title_xy[0] - 0.5, title_xy[1] - TITLE_TOP) if title_xy else (0, 0)
        vf = (vf or "null,").rstrip(",") + f"[tbv];movie={_filter_path(png)}[tbi];[tbv][tbi]overlay=W*{ox:.4f}:H*{oy:.4f},"
    if vertical and vertical_crop:
        vf += f"crop='min(iw,ih*4/5)':'min(ih,iw*5/4)',scale={VERTICAL_W}:{VERTICAL_PIC_H},setsar=1,"
        pic_h = VERTICAL_PIC_H
    elif vertical:
        w, h = _display_size(video_path)
        k = min(VERTICAL_W / w, VERTICAL_PIC_H / h)
        pic_w, pic_h = 2 * round(w * k / 2), 2 * round(h * k / 2)
        # Background: blurred small (cheap) then scaled up and darkened, so the sharp picture stands out on it.
        vf += (f"split[fg][bg];[bg]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=10,"
               f"scale={VERTICAL_W}:{VERTICAL_H},eq=brightness=-0.15[bgb];[fg]scale={pic_w}:{pic_h},setsar=1,")
    if vertical:
        # libass sizes text by frame height: scale it back to what the same FontSize gives on a 1080-high burn.
        font_size = max(8, round(font_size * 1080 / pic_h))
    if srt_path is not None:
        margin = f",MarginV={round(sub_margin * 288)}" if sub_margin is not None else ""  # SRT → ASS has PlayResY 288
        vf += f"subtitles={_filter_path(srt_path)}:force_style='FontSize={font_size},Outline=1,Shadow=0,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000{margin}',"
    if credit:
        top = CARD_BOTTOM + 0.015 if title_bar.strip() and not vertical and not title_xy else 0.035
        vf += _credit_filter(credit_file, credit_pos, credit_style, credit_font, credit_opacity, top, credit_xy) + ","
    for i, item in enumerate(texts or []):
        text_file = output_path.parent / f"layout_text_{i}.txt"
        text_file.write_text(item["text"], encoding="utf-8")  # a file with expansion off: any ':', '%' or quote is safe
        vf += (f"drawtext=textfile={_filter_path(text_file)}:expansion=none:font=Sans:fontsize=h*{TEXT_PX}:fontcolor=white"
               f":borderw=2:bordercolor=black:x=w*{item['x']:.4f}:y=h*{item['y']:.4f},")
    if vertical and vertical_crop:
        vf += f"pad={VERTICAL_W}:{VERTICAL_H}:0:{VERTICAL_BAND}:color={VERTICAL_BAND_COLOR},"
    elif vertical:
        bottom_y = VERTICAL_H - VERTICAL_BAND
        vf = (vf.rstrip(",") + f"[fgs];[bgb][fgs]overlay=(W-w)/2:{VERTICAL_BAND}+({VERTICAL_PIC_H}-h)/2,"
              f"drawbox=0:0:{VERTICAL_W}:{VERTICAL_BAND}:color={VERTICAL_BAND_COLOR}:t=fill,"
              f"drawbox=0:{bottom_y}:{VERTICAL_W}:{VERTICAL_BAND}:color={VERTICAL_BAND_COLOR}:t=fill,")
    if vertical:
        bottom_centre = VERTICAL_BAND + VERTICAL_PIC_H + VERTICAL_BAND // 2
        for name, text, y in (("title_top", title_top, VERTICAL_BAND // 2), ("title_bottom", title_bottom, bottom_centre)):
            if text.strip():
                title_file = output_path.parent / f"{name}.txt"
                title_file.write_text(text.strip(), encoding="utf-8")
                vf += _title_filter(title_file, text.strip(), y) + ","
    vf = vf.strip(",")
    try:
        _run_encode(["ffmpeg", "-y", "-i", str(video_path), *(["-vf", vf] if vf else [])],
                    [*(["-c:a", "copy"] if keep_audio else ["-an"]), str(part)])
        part.replace(output_path)
    finally:
        part.unlink(missing_ok=True)
    return output_path


def trim_video(video_path: Path, output_path: Path, start: str = "", end: str = "") -> Path:
    """Cut [start, end] out of `video_path` (ffmpeg time syntax, e.g. "90" or "1:30"; empty = from start / to end).
    Re-encodes so the cut is frame-exact: a stream copy would start at the previous keyframe."""
    require_tool("ffmpeg")
    _run_encode(["ffmpeg", "-y", *(["-ss", start] if start else []), *(["-to", end] if end else []), "-i", str(video_path)],
                ["-c:a", "aac", "-b:a", "192k", str(output_path)])
    return output_path


def remove_section(video_path: Path, output_path: Path, start: float, end: float | None) -> Path:
    """Drop seconds [start, end) from one of our own outputs and close the gap (`end=None`: to the end of the video).
    Picture and sound are cut in one re-encode; soft subtitles don't survive an ffmpeg cut with usable times
    (a concat of two trims kept the removed cue and left the later one unshifted), so they are read out,
    shifted here and muxed back."""
    require_tool("ffmpeg")
    kinds = {s["codec_type"] for s in probe_media(video_path)["streams"]}
    av_path = output_path.with_suffix(".av.mp4") if "subtitle" in kinds else output_path
    keep = [(0.0, start)] if start > 0 else []
    if end is not None:
        keep.append((end, None))
    graph, maps = [], []
    for stream, prefix, present in (("v", "", True), ("a", "a", "audio" in kinds)):
        if not present:
            continue
        for i, (a, b) in enumerate(keep):
            span = f"start={a}" + (f":end={b}" if b is not None else "")
            graph.append(f"[0:{stream}:0]{prefix}trim={span},{prefix}setpts=PTS-STARTPTS[{stream}{i}]")
        graph.append("".join(f"[{stream}{i}]" for i in range(len(keep)))
                     + f"concat=n={len(keep)}:v={int(stream == 'v')}:a={int(stream == 'a')}[{stream}]")
        maps += ["-map", f"[{stream}]"]
    _run_encode(["ffmpeg", "-y", "-i", str(video_path), "-filter_complex", ";".join(graph), *maps],
                ["-c:a", "aac", "-b:a", "192k", str(av_path)])
    if av_path != output_path:
        srt_path = output_path.with_suffix(".srt")
        try:
            run_command(["ffmpeg", "-y", "-i", str(video_path), "-map", "0:s:0", "-f", "srt", str(srt_path)])
            blocks = cut_blocks(parse_srt(srt_path.read_text(encoding="utf-8")), start, end)
            if blocks:  # an SRT with no cue breaks the mux
                srt_path.write_text(write_srt(blocks), encoding="utf-8")
                mux_soft_subtitles(av_path, srt_path, output_path)
            else:
                av_path.replace(output_path)
        finally:
            av_path.unlink(missing_ok=True)
            srt_path.unlink(missing_ok=True)
    return output_path


def replace_audio(video_path: Path, audio_source: Path, output_path: Path) -> Path:
    """Video stream of `video_path` + audio (and soft subs) of `audio_source`, all stream-copied."""
    require_tool("ffmpeg")
    run_command([
        "ffmpeg", "-y", "-i", str(video_path), "-i", str(audio_source),
        "-map", "0:v:0", "-map", "1:a?", "-map", "1:s?", "-c", "copy", str(output_path),  # no -shortest: see tts.py
    ])
    return output_path
