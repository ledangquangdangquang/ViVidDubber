from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import re
from types import SimpleNamespace

from .subtitle import SubtitleBlock, seconds_to_srt_time, srt_time_to_seconds, write_srt


class TranscriptionError(RuntimeError):
    pass


def group_sentences(
    segments, pause: float = 0.6, soft_chars: int = 150, seg_chars: int = 250, max_chars: int = 300,
    stray_gap: float = 3.0, stray_chars: int = 20,
) -> list[tuple[float, float, str]]:
    """Regroup Whisper words (across segments) into whole sentences so translation/TTS get full context.

    Cuts at . ? !; when Whisper skipped punctuation, falls back to a pause >= `pause` s (once the text
    is >= soft_chars), a segment end (once >= seg_chars), and finally a hard max_chars cap.
    Any silence >= stray_gap also cuts, so a short unpunctuated line in a sparse-dialogue video does not
    stay on screen through the silence and merge with whatever is said a minute later.
    Whisper sometimes drops a sentence's first word(s) seconds before the rest (over music/B-roll);
    a fragment < stray_chars followed by a gap >= stray_gap re-anchors the cue start after the gap,
    otherwise the sub shows early and the dub finishes long before the cue ends.
    """
    words = [(w, i == len(seg.words) - 1) for seg in segments for i, w in enumerate(seg.words or [])]
    chunks: list[tuple[float, float, str]] = []
    current: list = []
    start = 0.0
    for i, (w, seg_end) in enumerate(words):
        if not current:
            start = w.start
        current.append(w)
        text = "".join(x.word for x in current).strip()
        gap = words[i + 1][0].start - w.end if i + 1 < len(words) else 0.0
        if (
            w.word.strip().endswith((".", "?", "!", "。", "？", "！"))
            or (gap >= pause and len(text) >= soft_chars)
            or (seg_end and len(text) >= seg_chars)
            or len(text) >= max_chars
            or (gap >= stray_gap and len(text) >= stray_chars)
        ):
            chunks.append((start, current[-1].end, text))
            current = []
        elif gap >= stray_gap and len(text) < stray_chars:
            start = words[i + 1][0].start
    if current:
        chunks.append((start, current[-1].end, "".join(x.word for x in current).strip()))
    return [c for c in chunks if c[2]]


def regroup_cues(blocks: list[SubtitleBlock], source_lang: str = "en") -> list[SubtitleBlock]:
    """Ready-made subtitles (YouTube's) are screen lines, not sentences: regroup them with the same
    rules as Whisper output, each cue standing in for one word."""
    cjk = source_lang in _PUNCTUATION_PROMPTS
    segments = [
        SimpleNamespace(words=[SimpleNamespace(
            start=srt_time_to_seconds(b.start), end=srt_time_to_seconds(b.end),
            word=("" if cjk else " ") + re.sub(r"<[^>]+>|\{\\[^}]*\}", "", b.text),  # <i>, {\an8}
        )])
        for b in blocks
    ]
    chunks = group_sentences(segments, **(_CJK_LIMITS if cjk else {}))
    return [SubtitleBlock(i, seconds_to_srt_time(s), seconds_to_srt_time(e), t) for i, (s, e, t) in enumerate(chunks, 1)]


# A CJK character carries ~3x the speech of a Latin one, so the char caps shrink to keep cues the same length.
_CJK_LIMITS = {"soft_chars": 50, "seg_chars": 80, "max_chars": 100, "stray_chars": 7}
# Without a prompt Whisper drops all punctuation in zh/ja (and writes Traditional Chinese), so every cue
# would hit the char cap. `hotwords` rides on every 30s window; `initial_prompt` only on the first one
# once condition_on_previous_text=False.
# ja is sample dialogue, not an instruction: "以下は日本語の文章です。句読点を付けてください。" made Whisper end
# windows early and echo the prompt (job abfaacf660d1: 3:15-4:13 of clear speech gone, then "日本語の文章は…"
# as a cue). Sample dialogue, GPU int8_float16 on two 1-2.5 h videos: 1.4 vs 3.0 / 1.2 vs 1.5 min of VAD
# speech left without a cue, 95%+ cues punctuated, no echo.
_PUNCTUATION_PROMPTS = {
    "zh": "以下是普通话的句子，使用简体中文。",
    "ja": "うん、そうだね。本当に？ちょっと待って。",
}


class FasterWhisperTranscriber:
    def __init__(
        self, model_name: str = "small", device: str | None = None, compute_type: str | None = None,
        free_vram: Callable[[], bool] | None = None,
    ):
        self.model_name = model_name
        self.device = device or os.environ.get("WHISPER_DEVICE", "cpu")
        self.compute_type = compute_type or os.environ.get("WHISPER_COMPUTE_TYPE", "int8")
        if self.device == "cpu" and "float16" in self.compute_type:  # (b)float16 types are GPU-only in ctranslate2
            self.compute_type = "int8"
        # Called once on a CUDA error before falling back to CPU; returns True if it freed VRAM worth a GPU retry.
        self.free_vram = free_vram

    def transcribe_to_srt(
        self,
        audio_path: Path,
        srt_path: Path,
        source_lang: str = "en",
        # Off for a Demucs vocals track: Silero VAD drops shouted dialogue under loud music/SFX (job 2fbb93bf0aef,
        # zh battle scene: 0.9s of 246s kept). The track is already silent where nobody speaks.
        vad_filter: bool = True,
    ) -> list[SubtitleBlock]:
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise TranscriptionError("Missing faster-whisper. Install dependencies.") from exc

        kwargs = {"language": source_lang, "vad_filter": vad_filter}
        if not vad_filter:
            # Without it, a music stretch looped "I'm sorry." x15 (en job a325c1a90c4a) and made up "词曲 李宗盛" (zh).
            kwargs["hallucination_silence_threshold"] = 2.0
        blocks, _ = self._run_transcription(WhisperModel, audio_path, kwargs)
        srt_path.write_text(write_srt(blocks), encoding="utf-8")
        return blocks

    def _run_transcription(self, whisper_model, audio_path: Path, kwargs: dict) -> tuple[list[SubtitleBlock], str]:
        model = segments = None
        try:
            model = whisper_model(
                self.model_name,
                device=self.device,
                compute_type=self.compute_type,
            )
            beam_size = int(os.environ.get("WHISPER_BEAM_SIZE", "1"))
            segments, info = model.transcribe(
                str(audio_path),
                beam_size=beam_size,
                word_timestamps=True,
                # Conditioned on the previous window, one window that drops punctuation makes every later one drop
                # it too (91-min interview: none after 9:47 -> 354 run-on cues of ~207 chars). Independent windows
                # kept it all the way through (1,279 sentence marks) and ran a bit faster.
                condition_on_previous_text=False,
                # Not the video title as extra hotwords: on a 25-min zh video it fixed 栈道 (站道) but halved the
                # punctuation or, as "关键词：<title>", looped (哈喽 x26, 岳 x30) and merged cues (389 -> 204 segments).
                hotwords=_PUNCTUATION_PROMPTS.get(kwargs.get("language")),
                **kwargs,
            )
            chunks = group_sentences(segments, **(_CJK_LIMITS if kwargs.get("language") in _PUNCTUATION_PROMPTS else {}))
            blocks = [
                SubtitleBlock(
                    index=i,
                    start=seconds_to_srt_time(start),
                    end=seconds_to_srt_time(end),
                    text=text,
                )
                for i, (start, end, text) in enumerate(chunks, 1)
            ]
            return blocks, info.language
        except Exception as exc:
            if self.device == "cpu" or not any(m in str(exc).lower() for m in ("cuda", "cublas", "cudnn", "gpu")):
                raise TranscriptionError(str(exc)) from exc
            error = str(exc)
        # Retry outside the except block and after dropping our refs, or the failed model stays in VRAM.
        model = segments = None
        free_vram, self.free_vram = self.free_vram, None
        if free_vram is not None and free_vram():
            print(f"[Whisper Warning] {error[:160]}; freed VRAM, retrying on {self.device}")
        else:
            self.device = "cpu"
            self.compute_type = "int8"
        return self._run_transcription(whisper_model, audio_path, kwargs)
