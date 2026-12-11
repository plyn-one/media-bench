"""Synthetic speech pipeline. No remote inference; model files are public."""
import hashlib
import json
import os
import re
import tempfile
import time
import traceback
import unicodedata
import wave
from pathlib import Path

from faster_whisper import WhisperModel
from huggingface_hub import snapshot_download
from bench import ff, run, verify

MODEL = "Systran/faster-whisper-small"
REVISION = "536b0662742c02347bc0e980a01041f333bce120"
SAMPLES = {
    "en": ("Today we are testing a simple video editor.", "This sentence is not needed.", "The final video has subtitles."),
    "pl": ("Dzisiaj testujemy prosty montaż wideo.", "To zdanie jest niepotrzebne.", "Gotowy film ma napisy."),
    "ru": ("Сегодня мы проверяем простой видеомонтаж.", "Это предложение не нужно.", "Готовое видео содержит субтитры."),
    "be": ("Сёння мы правяраем просты відэамантаж.", "Гэты сказ не патрэбны.", "Гатовае відэа мае субцітры."),
}

def words(text):
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFC", text).casefold())

def wer(reference, actual):
    a, b = words(reference), words(actual)
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        next_row = [i]
        for j, y in enumerate(b, 1):
            next_row.append(min(row[j] + 1, next_row[-1] + 1, row[j-1] + (x != y)))
        row = next_row
    return row[-1] / len(a)

def timestamp(ms):
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, milli = divmod(rem, 1000)
    return f"{h:02}:{m:02}:{s:02},{milli:03}"

def stage(name):
    Path("speech-stage.txt").write_text(name, encoding="utf-8")


def trial(model, root, lang, phrases):
    stage(lang + "-synthesis")
    cwd = root / lang
    cwd.mkdir()
    clips = []
    rate = None
    for i, phrase in enumerate(phrases):
        path = cwd / f"part{i}.wav"
        run(["espeak-ng", "-v", lang, "-s", "145", "-w", str(path), phrase], cwd)
        with wave.open(str(path), "rb") as f:
            assert f.getnchannels() == 1 and f.getsampwidth() == 2
            rate = rate or f.getframerate()
            assert f.getframerate() == rate
            clips.append(f.readframes(f.getnframes()) + b"\0\0" * (rate // 2))
    durations = [len(c) / (rate * 2) for c in clips]
    with wave.open(str(cwd / "source.wav"), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes(b"".join(clips))
    stage(lang + "-edit")
    total = sum(durations)
    a, b = durations[0], sum(durations[:2])
    expected = (durations[0] + durations[2]) / 1.15
    ff(cwd, "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30", "-i", "source.wav", "-t", str(total), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "source.mp4")
    source_hash = hashlib.sha256((cwd/"source.mp4").read_bytes()).hexdigest()
    filters = (
        f"[0:v]trim=0:{a},setpts=PTS-STARTPTS[v0];[0:a]atrim=0:{a},asetpts=PTS-STARTPTS[a0];"
        f"[0:v]trim={b}:{total},setpts=PTS-STARTPTS[v1];[0:a]atrim={b}:{total},asetpts=PTS-STARTPTS[a1];"
        "[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a];"
        "[v]setpts=PTS/1.15,crop=202:360,scale=360:640,fps=30[outv];[a]atempo=1.15[outa]"
    )
    ff(cwd, "-i", "source.mp4", "-filter_complex", filters, "-map", "[outv]", "-map", "[outa]", "-c:v", "libx264", "-c:a", "aac", "edited.mp4")
    verify(cwd, "edited.mp4", expected, (360, 640))
    stage(lang + "-recognition")
    started = time.monotonic()
    segments, info = model.transcribe(str(cwd/"edited.mp4"), language=lang, beam_size=5, word_timestamps=True, condition_on_previous_text=False)
    segments = list(segments)
    elapsed = time.monotonic() - started
    recognized = " ".join(s.text.strip() for s in segments)
    assert words(recognized), f"No speech recognized: {lang}"
    stage(lang + "-timestamps")
    duration_ms = round(info.duration * 1000)
    cues, last = [], 0
    word_count = 0
    for s in segments:
        for w in s.words or []:
            assert 0 <= w.start <= w.end <= info.duration + .15, (lang, w)
            word_count += 1
        start = max(last, round(s.start*1000), 0)
        end = min(duration_ms, round(s.end*1000))
        if end > start and s.text.strip():
            cues.append(f"{len(cues)+1}\n{timestamp(start)} --> {timestamp(end)}\n{s.text.strip()}\n")
            last = end
    assert cues and word_count, (lang, recognized)
    (cwd/"captions.srt").write_text("\n".join(cues), encoding="utf-8")
    stage(lang + "-captions")
    ff(cwd, "-i", "edited.mp4", "-vf", "subtitles=captions.srt:force_style='FontName=DejaVu Sans,FontSize=18'", "-c:v", "libx264", "-c:a", "copy", "captioned.mp4")
    verify(cwd, "captioned.mp4", expected, (360, 640))
    assert hashlib.sha256((cwd/"source.mp4").read_bytes()).hexdigest() == source_hash
    reference = phrases[0] + " " + phrases[2]
    result = {"language":lang,"reference":reference,"recognized":recognized,
              "wer":round(wer(reference, recognized),3),"asr_seconds":round(elapsed,3),
              "edited_seconds":round(info.duration,3),"cues":len(cues),"words":word_count}
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return result

def main():
    with tempfile.TemporaryDirectory(prefix="speech-bench-") as directory:
        root = Path(directory)
        stage("model-download")
        model_dir = snapshot_download(MODEL, revision=REVISION, allow_patterns=["config.json","model.bin","tokenizer.json","vocabulary.*","preprocessor_config.json"])
        stage("model-load")
        model = WhisperModel(model_dir, device="cpu", compute_type="int8", cpu_threads=4, local_files_only=True)
        results = [trial(model, root, lang, samples) for lang, samples in SAMPLES.items()]
        stage("report")
        report = {"model":MODEL, "revision":REVISION, "results":results}
        Path("speech-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        if os.getenv("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
                f.write("### Synthetic speech diagnostics (not production accuracy)\n\n| Language | WER | ASR seconds | Cues |\n|---|---:|---:|---:|\n")
                for r in results:
                    f.write(f"| {r['language']} | {r['wer']:.1%} | {r['asr_seconds']} | {r['cues']} |\n")

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        frames = [f for f in traceback.extract_tb(exc.__traceback__) if Path(f.filename).name == "speech_bench.py"]
        line = frames[-1].lineno if frames else 0
        # Only synthetic-stage identifiers and exception classes are public diagnostics.
        with open("speech-stage.txt", "a", encoding="utf-8") as f:
            f.write(f"-{type(exc).__name__}-L{line}")
        raise
