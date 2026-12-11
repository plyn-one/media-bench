"""Diagnostic comparison on the same public FLEURS test utterances."""
import json
import os
import sys
import time
from pathlib import Path
import tempfile

import pyarrow.parquet as pq
from faster_whisper import WhisperModel
from huggingface_hub import hf_hub_download, snapshot_download
from speech_bench import words, wer

DATASET = "google/fleurs"
DATA_REVISION = "70bb2e84b976b7e960aa89f1c648e09c59f894dd"
MODELS = {
    "small": ("Systran/faster-whisper-small", "536b0662742c02347bc0e980a01041f333bce120"),
    "turbo": ("dropbox-dash/faster-whisper-large-v3-turbo", "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf"),
}
LANGS = {"en":"en_us", "pl":"pl_pl", "ru":"ru_ru", "be":"be_by"}
COUNT = 8

def diagnostic(value):
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write("result=" + value + "\n")

def samples(config):
    path = hf_hub_download(DATASET, filename=f"parquet-data/{config}/test-00000-of-00001.parquet",
                           repo_type="dataset", revision=DATA_REVISION)
    table = pq.ParquetFile(path)
    n = table.metadata.num_rows
    assert n >= COUNT
    # Fixed quantile rows, same in every model run. Decode public WAV bytes only.
    indices = [((2*i+1)*n)//(2*COUNT) for i in range(COUNT)]
    cursor = 0
    selected = []
    for group in range(table.num_row_groups):
        count = table.metadata.row_group(group).num_rows
        wanted = [i for i in indices if cursor <= i < cursor+count]
        if wanted:
            batch = table.read_row_group(group, columns=["audio","transcription","id"])
            for index in wanted:
                row = batch.slice(index-cursor,1).to_pylist()[0]
                selected.append((index, row))
        cursor += count
    assert [i for i,_ in selected] == indices
    return selected

def main():
    key = sys.argv[1]
    model_id, revision = MODELS[key]
    stage = "model"
    diagnostic(key + " model-load")
    try:
        model_path = snapshot_download(model_id, revision=revision,
                         allow_patterns=["config.json","model.bin","tokenizer.json","vocabulary.*","preprocessor_config.json"])
        model = WhisperModel(model_path, device="cpu", compute_type="int8",
                             cpu_threads=4, local_files_only=True)
        results = []
        with tempfile.TemporaryDirectory(prefix="fleurs-bench-") as temp:
            path = Path(temp)/"utterance.wav"
            for lang, config in LANGS.items():
                stage = lang+"-data"
                data = samples(config)
                rows = []
                for index, row in data:
                    stage = lang+"-decode"
                    audio = row["audio"]["bytes"]
                    assert isinstance(audio, bytes) and audio
                    path.write_bytes(audio)
                    ref = row["transcription"]
                    n = len(words(ref))
                    assert n > 0
                    started = time.monotonic()
                    segments, info = model.transcribe(str(path), language=lang,
                        beam_size=5, condition_on_previous_text=False)
                    hypothesis = " ".join(s.text.strip() for s in segments)
                    elapsed = time.monotonic()-started
                    assert info.duration > 0
                    rows.append({"row":index,"id":row["id"],"words":n,
                        "errors":round(wer(ref,hypothesis)*n),
                        "audio_seconds":info.duration,"asr_seconds":elapsed})
                errors = sum(r["errors"] for r in rows)
                total_words = sum(r["words"] for r in rows)
                audio_seconds = sum(r["audio_seconds"] for r in rows)
                asr_seconds = sum(r["asr_seconds"] for r in rows)
                result = {"language":lang,"wer":errors/total_words,
                          "audio_seconds":audio_seconds,"asr_seconds":asr_seconds,
                          "rtf":asr_seconds/audio_seconds,"rows":rows}
                results.append(result)
                print(json.dumps({k:v for k,v in result.items() if k!="rows"}),flush=True)
        report = {"dataset":DATASET,"dataset_revision":DATA_REVISION,"license":"CC BY 4.0",
                  "model":model_id,"model_revision":revision,"samples_per_language":COUNT,
                  "results":results}
        Path(f"fleurs-{key}.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
        diagnostic(key+" "+" ".join(f"{r['language']}:{r['wer']:.0%}/{r['rtf']:.2f}x" for r in results))
        if os.getenv("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as f:
                f.write(f"### {key}: FLEURS, CC BY 4.0; {COUNT} test rows/language\n\n")
                f.write("| Language | WER | Audio sec | ASR sec | RTF |\n|---|---:|---:|---:|---:|\n")
                for r in results:
                    f.write(f"| {r['language']} | {r['wer']:.1%} | {r['audio_seconds']:.1f} | {r['asr_seconds']:.1f} | {r['rtf']:.2f} |\n")
    except Exception as exc:
        diagnostic(f"{key} failed {stage} {type(exc).__name__}")
        raise

if __name__ == "__main__":
    main()
