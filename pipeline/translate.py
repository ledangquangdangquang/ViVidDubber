from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import MODEL_LOAD_LOCK
from .subtitle import SubtitleBlock


class TranslationError(RuntimeError):
    pass


def _translate_blocks(
    translator,
    blocks: list[SubtitleBlock],
    source_lang: str,
    target_lang: str,
    batch_size: int,
) -> list[SubtitleBlock]:
    if not hasattr(translator, "warnings"):
        translator.warnings = []
    # Batch lines of similar length: generate runs until a batch's longest line is done, so mixing short
    # and long lines wastes steps (50 lines on an RTX 3050: 16.3s in file order, 11.0s length-sorted).
    order = list(range(len(blocks)))
    if getattr(translator, "sort_by_length", True):
        order.sort(key=lambda i: len(blocks[i].text))
    translated: list[SubtitleBlock | None] = [None] * len(blocks)
    failed: list[int] = []
    for start in range(0, len(order), batch_size):
        idxs = order[start : start + batch_size]
        texts = [blocks[i].text for i in idxs]
        translated_texts = translator._translate_texts(texts, source_lang, target_lang)
        if len(translated_texts) != len(idxs):
            # Count mismatch means alignment is unknown: redo every line on its own.
            translated_texts = []
            for text in texts:
                single = translator._translate_texts([text], source_lang, target_lang)
                translated_texts.append(single[0] if len(single) == 1 else "")
        for i, text in zip(idxs, translated_texts):
            block = blocks[i]
            ok = bool(text and text.strip())
            if not ok:
                failed.append(i)
            translated[i] = SubtitleBlock(
                index=block.index, start=block.start, end=block.end, text=text.strip() if ok else block.text
            )
    for i in sorted(failed):
        translator.warnings.append(f"dòng {blocks[i].index} chưa dịch được, giữ câu gốc")
    return translated


_LANG_NAMES: dict[str, str] = {
    "en": "English",
    "vi": "Vietnamese",
    "ja": "Japanese",
    "ko": "Korean",
    "zh": "Chinese",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
    "pt": "Portuguese",
    "ru": "Russian",
    "ar": "Arabic",
    "th": "Thai",
    "id": "Indonesian",
}


def _lang_name(code: str) -> str:
    return _LANG_NAMES.get(code, code)


class _BatchTranslator:
    batch_size: int
    warnings: list[str]

    def translate_blocks(
        self,
        blocks: list[SubtitleBlock],
        source_lang: str = "en",
        target_lang: str = "vi",
        batch_size: int | None = None,
    ) -> list[SubtitleBlock]:
        if not blocks:
            return []
        self.warnings = []
        return _translate_blocks(self, blocks, source_lang, target_lang, batch_size or self.batch_size)

    def _translate_texts(self, texts: list[str], source_lang: str, target_lang: str) -> list[str]:
        raise NotImplementedError


class GoogleTranslator:
    def __init__(self):
        self.warnings: list[str] = []

    def translate_blocks(
        self,
        blocks: list[SubtitleBlock],
        source_lang: str = "en",
        target_lang: str = "vi",
    ) -> list[SubtitleBlock]:
        if not blocks:
            return []

        self.warnings = []
        src = "en" if source_lang in {"auto", None, ""} else source_lang
        tgt = target_lang or "vi"
        translated: list[str] = []
        failed: list[int] = []

        for i in range(0, len(blocks), 20):
            chunk = [b.text for b in blocks[i : i + 20]]
            parts = self._translate_chunk(chunk, src, tgt)
            if len(parts) != len(chunk):
                parts = []
                for text in chunk:
                    single = self._translate_chunk([text], src, tgt, retries=1)
                    parts.append(single[0] if len(single) == 1 else "")

            for block, part in zip(blocks[i : i + 20], parts):
                if part.strip():
                    translated.append(part.strip())
                else:
                    failed.append(block.index)
                    translated.append(block.text)

        for idx in failed[:10]:
            self.warnings.append(f"dòng {idx} chưa dịch được, giữ câu gốc")
        if len(failed) > 10:
            self.warnings.append(
                f"…và {len(failed) - 10} dòng khác chưa dịch được (có thể do mạng hoặc Google rate-limit)"
            )

        return [
            SubtitleBlock(
                index=b.index,
                start=b.start,
                end=b.end,
                text=t,
            )
            for b, t in zip(blocks, translated)
        ]

    def _translate_chunk(self, texts: list[str], src: str, tgt: str, retries: int = 3) -> list[str]:
        joined = "\n".join(texts)
        url = (
            f"https://translate.googleapis.com/translate_a/single"
            f"?client=gtx&sl={src}&tl={tgt}&dt=t&q={urllib.parse.quote(joined)}"
        )
        for attempt in range(retries):
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                full_trans = "".join(item[0] for item in data[0] if item and item[0])
                parsed = self._split_lines(full_trans, len(texts))
                if parsed is not None:
                    return parsed
            except Exception:
                pass
            time.sleep(2 * (attempt + 1))
        return []

    @staticmethod
    def _split_lines(full_translated: str, expected: int) -> list[str] | None:
        raw = full_translated.split("\n")
        for candidate in (raw, [x for x in raw if x.strip()]):
            if len(candidate) == expected:
                return [x.strip() for x in candidate]
        candidate = [x.strip() for x in raw if x.strip()]
        if len(candidate) > expected:
            return candidate[:expected]
        if len(candidate) < expected:
            candidate += [""] * (expected - len(candidate))
            return candidate
        return None


class GeminiTranslator(_BatchTranslator):
    """Online translation with the Gemini API (key from env GEMINI_API_KEY)."""

    sort_by_length = False  # an LLM translates better with neighbouring lines as context

    def __init__(self, api_key: str | None = None, model: str | None = None):
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY", "")
        if not self.api_key:
            raise TranslationError("Chưa có GEMINI_API_KEY: đặt biến môi trường rồi khởi động lại server.")
        primary = model or os.environ.get("GEMINI_MODEL", "gemini-flash-latest")
        # A model under load answers 503 "high demand" (or hangs) for minutes; the next one in line usually doesn't.
        fallbacks = os.environ.get("GEMINI_FALLBACK_MODELS", "gemini-flash-lite-latest").split(",")
        self.models = list(dict.fromkeys([primary] + [m.strip() for m in fallbacks if m.strip()]))
        self.batch_size = int(os.environ.get("GEMINI_BATCH_SIZE", "60"))
        self.warnings = []

    def _translate_texts(self, texts: list[str], source_lang: str, target_lang: str) -> list[str]:
        prompt = (
            f"Translate each {_lang_name(source_lang)} video subtitle line in this JSON array into natural, "
            f"spoken {_lang_name(target_lang)}. The lines are consecutive; use them as context. Return a JSON "
            f"array with exactly {len(texts)} strings, same order, translation only.\n\n"
            + json.dumps(texts, ensure_ascii=False)
        )
        body = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
                "responseSchema": {"type": "ARRAY", "items": {"type": "STRING"}},
            },
        }).encode("utf-8")
        errors: list[str] = []
        for attempt in range(6):
            if not self.models:
                break
            model = self.models[0]
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                data=body,
                headers={"Content-Type": "application/json", "x-goog-api-key": self.api_key},
            )
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                out = json.loads(data["candidates"][0]["content"]["parts"][0]["text"])
                return [str(x) for x in out] if isinstance(out, list) else []
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")[:300]
                if e.code == 404:  # model name unknown to this key: drop it, try the next
                    self.models.pop(0)
                    errors.append(f"{model}: 404")
                    continue
                if e.code in {400, 401, 403}:  # bad key / request: retrying won't help
                    raise TranslationError(f"Gemini API lỗi {e.code} ({model}): {detail}") from e
                errors.append(f"{model}: HTTP {e.code}")  # 429 rate limit or 503 overloaded
            except (urllib.error.URLError, TimeoutError, KeyError, IndexError, ValueError) as e:
                errors.append(f"{model}: {e}")
            self.models.append(self.models.pop(0))  # rotate; a model that answers stays first for later batches
            if attempt < 5:
                time.sleep(3 * 2**attempt)  # 3..48s, ~93s total: outlasts a per-minute quota window
        raise TranslationError("Gemini API không phản hồi: " + "; ".join(errors[-6:]))


class EnViT5Translator(_BatchTranslator):
    """Offline translation with VietAI/envit5-translation (Transformers, GPU if available)."""
    _tokenizer = None
    _model = None
    _key = None  # (model, device) the shared model was loaded for
    _lock = __import__("threading").Lock()

    def __init__(self, model: str | None = None, device: str | None = None):
        self.model = model or os.environ.get("ENVIT5_MODEL", "VietAI/envit5-translation")
        self.batch_size = int(os.environ.get("ENVIT5_BATCH_SIZE", "20"))
        self.device = device or os.environ.get("ENVIT5_DEVICE", "")
        self.warnings: list[str] = []

    def _lazy_load(self):
        cls = type(self)  # the model is shared across jobs: assigning via self would keep it per instance
        with cls._lock:
            import torch
            device = self.device or ("cuda" if torch.cuda.is_available() else "cpu")
            key = (self.model, device)
            if cls._model is None or cls._key != key:
                try:
                    from transformers import AutoModelForSeq2SeqLM, AutoTokenizer
                except ImportError as exc:
                    raise TranslationError(
                        "EnViT5 needs 'transformers' + 'torch'. Install with: "
                        "uv add transformers torch"
                    ) from exc
                os.environ.setdefault("CC", "/usr/bin/gcc")
                cls._model = None  # drop the old one before loading the new
                with MODEL_LOAD_LOCK:
                    cls._tokenizer = AutoTokenizer.from_pretrained(self.model)
                    model = AutoModelForSeq2SeqLM.from_pretrained(self.model)
                    cls._model = model.to("cuda") if device != "cpu" else model
                cls._key = key
        return cls._model, cls._tokenizer

    def _translate_texts(self, texts: list[str], source_lang: str, target_lang: str) -> list[str]:
        model, tokenizer = self._lazy_load()
        src = source_lang.lower()
        tgt = target_lang.lower()
        encoded = tokenizer(
            [f"{src}: {t}" for t in texts],
            return_tensors="pt",
            padding=True,
            truncation=True,
            max_length=512,
        ).to(model.device)
        outputs = model.generate(**encoded, max_length=256)
        prefix = f"{tgt}: "
        result = []
        for o in outputs:
            text = tokenizer.decode(o, skip_special_tokens=True).strip()
            if text.startswith(prefix):
                text = text[len(prefix):].strip()
            result.append(text)
        return result


class HuggingFaceTranslator(_BatchTranslator):
    """Offline translation with tencent/Hy-MT2-1.8B via Transformers (GPU/CPU)."""
    _model = None
    _tokenizer = None
    _key = None  # (repo, device, quant) the shared model was loaded for
    _lock = __import__("threading").Lock()
    _HF_REPO = "tencent/Hy-MT2-1.8B"

    def __init__(self, model: str | None = None, device: str | None = None):
        self.repo = model or os.environ.get("HF_TRANSLATE_REPO", self._HF_REPO)
        self.batch_size = int(os.environ.get("HF_TRANSLATE_BATCH_SIZE", "20"))
        self.device = device or os.environ.get("HF_TRANSLATE_DEVICE", "")
        self.quant = os.environ.get("HF_TRANSLATE_QUANT", "4bit")
        self.warnings: list[str] = []

    def _lazy_load(self):
        cls = type(self)  # the model is shared across jobs: assigning via self would keep it per instance
        with cls._lock:
            import torch
            device = self.device or ("cuda" if torch.cuda.is_available() else "cpu")
            key = (self.repo, device, self.quant)
            if cls._model is None or cls._key != key:
                try:
                    from transformers import AutoModelForCausalLM, AutoTokenizer
                except ImportError as exc:
                    raise TranslationError(
                        "HuggingFace translate needs 'transformers' + 'torch'. "
                        "Install with: uv add transformers torch"
                    ) from exc
                os.environ.setdefault("CC", "/usr/bin/gcc")
                cls._model = None  # drop the old one before loading the new
                cls._tokenizer = AutoTokenizer.from_pretrained(self.repo)
                load_kwargs = {"dtype": torch.float16}
                if self.quant == "4bit" and torch.cuda.is_available():
                    try:
                        from transformers import BitsAndBytesConfig
                        load_kwargs = {
                            "quantization_config": BitsAndBytesConfig(
                                load_in_4bit=True,
                                bnb_4bit_compute_dtype=torch.float16,
                                bnb_4bit_use_double_quant=True,
                                bnb_4bit_quant_type="nf4",
                            ),
                        }
                    except ImportError:
                        self.warnings.append(
                            "bitsandbytes not installed; falling back to FP16 (add with `uv add bitsandbytes`)."
                        )
                with MODEL_LOAD_LOCK:
                    model = AutoModelForCausalLM.from_pretrained(self.repo, **load_kwargs)
                    cls._model = model.to("cuda" if device != "cpu" else "cpu")
                cls._key = key
        return cls._model, cls._tokenizer

    def _translate_texts(self, texts: list[str], source_lang: str, target_lang: str) -> list[str]:
        # One prompt per line, batched: no delimiter to lose, so outputs can never shift across lines.
        model, tokenizer = self._lazy_load()
        tgt_name = _lang_name(target_lang)
        prompts = [
            tokenizer.apply_chat_template(
                [{"role": "user", "content": (
                    f"Translate the following subtitle line into {tgt_name}, without additional explanation. "
                    "Keep it concise, roughly the same length as the source.\n\n" + text
                )}],
                tokenize=False,
                add_generation_prompt=True,
            )
            for text in texts
        ]
        tokenizer.padding_side = "left"
        if tokenizer.pad_token is None:
            tokenizer.pad_token = tokenizer.eos_token
        encoded = tokenizer(
            prompts, return_tensors="pt", padding=True, add_special_tokens=False, return_token_type_ids=False
        ).to(model.device)
        outputs = model.generate(
            **encoded,
            max_new_tokens=512,
            temperature=0.3,
            top_p=0.6,
            top_k=20,
            do_sample=True,
            pad_token_id=tokenizer.pad_token_id,
        )
        new_tokens = outputs[:, encoded["input_ids"].shape[1]:]
        return [t.strip() for t in tokenizer.batch_decode(new_tokens, skip_special_tokens=True)]
