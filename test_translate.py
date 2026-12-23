"""Minimal self-check for length-sorted translation batching. Run: python test_translate.py"""
from pipeline.subtitle import SubtitleBlock
from pipeline.translate import _translate_blocks


class FakeTranslator:
    def __init__(self, drop_batch: int | None = None):
        self.batches: list[list[str]] = []
        self.drop_batch = drop_batch  # return one line too few for this batch, to force the per-line fallback

    def _translate_texts(self, texts, source_lang, target_lang):
        self.batches.append(list(texts))
        out = ["" if t == "blank" else t.upper() for t in texts]
        return out[:-1] if len(self.batches) - 1 == self.drop_batch else out


def _blocks(*texts):
    return [SubtitleBlock(index=i + 1, start=f"00:00:0{i},000", end=f"00:00:0{i},900", text=t) for i, t in enumerate(texts)]


def test_sorted_batches_keep_original_order():
    blocks = _blocks("a much longer line here", "hi", "blank", "medium line", "yo")
    tr = FakeTranslator()
    out = _translate_blocks(tr, blocks, "en", "vi", batch_size=2)
    assert tr.batches == [["hi", "yo"], ["blank", "medium line"], ["a much longer line here"]]
    assert [b.text for b in out] == ["A MUCH LONGER LINE HERE", "HI", "blank", "MEDIUM LINE", "YO"]
    assert [(b.index, b.start, b.end) for b in out] == [(b.index, b.start, b.end) for b in blocks]
    assert tr.warnings == ["dòng 3 chưa dịch được, giữ câu gốc"]


def test_count_mismatch_falls_back_per_line():
    blocks = _blocks("one", "three", "two2")
    tr = FakeTranslator(drop_batch=0)
    out = _translate_blocks(tr, blocks, "en", "vi", batch_size=3)
    assert tr.batches[1:] == [["one"], ["two2"], ["three"]]
    assert [b.text for b in out] == ["ONE", "THREE", "TWO2"]


def test_gemini_file_order_and_errors():
    import io, json, urllib.error, urllib.request
    from pipeline.translate import GeminiTranslator, TranslationError

    sent = []

    def fake_urlopen(req, timeout):
        sent.append(req)
        prompt = json.loads(req.data)["contents"][0]["parts"][0]["text"]
        lines = json.loads(prompt[prompt.index("["):])
        reply = {"candidates": [{"content": {"parts": [{"text": json.dumps([l.upper() for l in lines])}]}}]}
        return io.BytesIO(json.dumps(reply).encode())

    real = urllib.request.urlopen
    urllib.request.urlopen = fake_urlopen
    try:
        tr = GeminiTranslator(api_key="k", model="m")
        out = tr.translate_blocks(_blocks("a much longer line", "hi", "yo"), batch_size=2)
        assert [b.text for b in out] == ["A MUCH LONGER LINE", "HI", "YO"]
        first = json.loads(sent[0].data)["contents"][0]["parts"][0]["text"]
        assert '["a much longer line", "hi"]' in first  # file order, not length order
        assert sent[0].get_header("X-goog-api-key") == "k"

        def denied(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, io.BytesIO(b"API key not valid"))

        urllib.request.urlopen = denied
        try:
            tr.translate_blocks(_blocks("x"))
            raise AssertionError("expected TranslationError")
        except TranslationError as e:
            assert "API key not valid" in str(e)
    finally:
        urllib.request.urlopen = real


def test_gemini_falls_back_when_overloaded():
    import io, json, time, urllib.error, urllib.request
    from pipeline.translate import GeminiTranslator

    hits = []

    def fake_urlopen(req, timeout):
        model = req.full_url.split("/models/")[1].split(":")[0]
        hits.append(model)
        if model == "busy":
            raise urllib.error.HTTPError(req.full_url, 503, "high demand", {}, io.BytesIO(b"{}"))
        if model == "gone":
            raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, io.BytesIO(b"{}"))
        reply = {"candidates": [{"content": {"parts": [{"text": json.dumps(["OK"])}]}}]}
        return io.BytesIO(json.dumps(reply).encode())

    real, real_sleep = urllib.request.urlopen, time.sleep
    urllib.request.urlopen, time.sleep = fake_urlopen, lambda s: None
    try:
        tr = GeminiTranslator(api_key="k", model="busy")
        tr.models = ["busy", "gone", "fine"]
        out = tr.translate_blocks(_blocks("a", "b"), batch_size=1)
        assert [b.text for b in out] == ["OK", "OK"]
        assert hits == ["busy", "gone", "fine", "fine"]  # 404 dropped, working model sticks for batch 2
    finally:
        urllib.request.urlopen, time.sleep = real, real_sleep


def test_google_merged_lines_are_redone_one_by_one():
    import io, json, time, urllib.parse, urllib.request
    from pipeline.translate import GoogleTranslator

    def fake_urlopen(req, timeout):
        text = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)["q"][0]
        out = "ONE TWO\nTHREE" if "\n" in text else text.upper()  # the batch comes back one line short
        return io.BytesIO(json.dumps([[[out]]]).encode())

    real, real_sleep = urllib.request.urlopen, time.sleep
    urllib.request.urlopen, time.sleep = fake_urlopen, lambda s: None
    try:
        tr = GoogleTranslator()
        assert [b.text for b in tr.translate_blocks(_blocks("one", "two", "three"))] == ["ONE", "TWO", "THREE"]
        assert tr.warnings == []
    finally:
        urllib.request.urlopen, time.sleep = real, real_sleep


def test_claude_uses_the_plan_and_reports_errors():
    import json, os, shutil, subprocess
    from types import SimpleNamespace
    from pipeline.translate import ClaudeTranslator, TranslationError, claude_ready

    login = {"authMethod": "claude.ai", "subscriptionType": "pro"}
    calls, prompts = [], []
    limit = False

    def fake_run(cmd, input, env, **kw):
        assert "ANTHROPIC_API_KEY" not in env and "CLAUDE_CODE_USE_BEDROCK" not in env  # never the paid API
        if cmd[1] == "auth":
            return SimpleNamespace(stdout=json.dumps(login), stderr="")
        lines = json.loads(input[input.rindex("\n["):])
        prompts.append(input)
        calls.append(lines)
        reply = {"is_error": True, "result": "usage limit reached"} if limit else {
            "is_error": False, "structured_output": {"lines": [l.upper() for l in lines]}}
        return SimpleNamespace(stdout=json.dumps(reply), stderr="")

    real_run, real_which, real_env = subprocess.run, shutil.which, dict(os.environ)
    subprocess.run, shutil.which = fake_run, lambda name: "/bin/claude"
    os.environ.update(ANTHROPIC_API_KEY="k", CLAUDE_CODE_USE_BEDROCK="1")
    try:
        tr = ClaudeTranslator()
        out = tr.translate_blocks(_blocks("a much longer line", "hi", "yo"), batch_size=2)
        assert [b.text for b in out] == ["A MUCH LONGER LINE", "HI", "YO"]
        assert calls == [["a much longer line", "hi"], ["yo"]]  # file order, not length order
        assert "already translated" not in prompts[0]
        assert '["hi", "HI"]]' in prompts[1]  # the next batch sees the earlier lines with their translation
        limit = True
        try:
            tr.translate_blocks(_blocks("x"))
            raise AssertionError("expected TranslationError")
        except TranslationError as e:
            assert "usage limit reached" in str(e)
        login = {"authMethod": "api_key"}
        assert not claude_ready()
        shutil.which = lambda name: None
        assert not claude_ready()
    finally:
        subprocess.run, shutil.which = real_run, real_which
        os.environ.clear()
        os.environ.update(real_env)


def test_failed_run_keeps_its_finished_batches():
    import tempfile
    from pathlib import Path
    from pipeline.translate import _BatchTranslator, TranslationError

    class Flaky(_BatchTranslator):
        sort_by_length, batch_size, fail_on = False, 2, None

        def __init__(self, partial):
            self.partial, self.previous, self.sent = partial, [], []

        def _translate_texts(self, texts, source_lang, target_lang):
            if self.fail_on in texts:
                raise TranslationError("usage limit reached")
            self.sent += texts
            return [t.upper() for t in texts]

    with tempfile.TemporaryDirectory() as d:
        partial, blocks = Path(d) / "vi.partial.json", _blocks("a", "b", "c", "d", "e")
        first = Flaky(partial)
        first.fail_on = "e"
        try:
            first.translate_blocks(blocks)
            raise AssertionError("expected TranslationError")
        except TranslationError:
            pass
        second = Flaky(partial)
        assert [b.text for b in second.translate_blocks(blocks)] == ["A", "B", "C", "D", "E"]
        assert second.sent == ["e"]  # only what was missing
        assert second.previous[:2] == [["a", "A"], ["b", "B"]]  # still context for the next batch
        partial.write_text("[[", encoding="utf-8")  # cut off by a power loss: start over
        assert len(Flaky(partial).translate_blocks(blocks)) == 5


def test_cpu_translator_stays_off_the_gpu():
    import types
    import torch
    import transformers
    from pipeline.translate import HuggingFaceTranslator

    class Local(HuggingFaceTranslator):  # own model slot, so the shared one is untouched
        pass

    got = {}
    model = types.SimpleNamespace(to=lambda device: got.update(device=device))
    real = transformers.AutoModelForCausalLM, transformers.AutoTokenizer, torch.cuda.is_available
    transformers.AutoModelForCausalLM = types.SimpleNamespace(from_pretrained=lambda repo, **kw: got.update(kw) or model)
    transformers.AutoTokenizer = types.SimpleNamespace(from_pretrained=lambda repo: None)
    torch.cuda.is_available = lambda: True
    try:
        Local(device="cpu")._lazy_load()
    finally:
        transformers.AutoModelForCausalLM, transformers.AutoTokenizer, torch.cuda.is_available = real
    assert got["device"] == "cpu" and "quantization_config" not in got, got


if __name__ == "__main__":
    test_failed_run_keeps_its_finished_batches()
    test_cpu_translator_stays_off_the_gpu()
    test_claude_uses_the_plan_and_reports_errors()
    test_google_merged_lines_are_redone_one_by_one()
    test_gemini_falls_back_when_overloaded()
    test_sorted_batches_keep_original_order()
    test_count_mismatch_falls_back_per_line()
    test_gemini_file_order_and_errors()
    print("ok")
