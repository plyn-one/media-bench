"""Experimental offline job adapter. The caller must supply an isolated job mount."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

MODEL = "Systran/faster-whisper-small"
REVISION = "536b0662742c02347bc0e980a01041f333bce120"
MAX_BYTES = 128 * 1024 * 1024
MAX_INPUT_MS = 120000
PROFILES = {"vertical": (360, 640), "landscape": (640, 360)}
LANGUAGES = {"en", "pl", "ru"}

class Refused(Exception):
    pass

def require(condition, code):
    if not condition:
        raise Refused(code)

def timestamp(ms):
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, milli = divmod(rem, 1000)
    return f"{h:02}:{m:02}:{s:02},{milli:03}"

def exact(obj, keys):
    require(type(obj) is dict and set(obj) == set(keys), "invalid_fields")

def integer(value, low, high):
    require(type(value) is int and low <= value <= high, "invalid_integer")
    return value

def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate_key")
        result[key] = value
    return result

def regular(path, limit):
    require(not path.is_symlink() and path.is_file(), "not_regular_file")
    st = path.stat()
    require(stat.S_ISREG(st.st_mode) and 0 < st.st_size <= limit, "file_size")
    return st.st_size

def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

def validate_cues(cues, duration_ms):
    require(type(cues) is list and 0 < len(cues) <= 200, "invalid_cues")
    last = 0
    chars = 0
    for cue in cues:
        exact(cue, ["start_ms", "end_ms", "text"])
        start = integer(cue["start_ms"], last, duration_ms)
        end = integer(cue["end_ms"], start+1, duration_ms)
        value = cue["text"]
        require(type(value) is str and 0 < len(value) <= 240 and value.strip()
                and all(c.isprintable() for c in value) and not any(c in value for c in "\\{}<>"),
                "invalid_caption_text")
        chars += len(value.encode("utf-8"))
        last = end
    require(chars <= 24000, "caption_budget")
    return cues

def validate(spec, source_ms):
    exact(spec, ["version", "source_sha256", "keep_ms", "speed_percent", "profile", "captions", "max_clip_ms"])
    require(type(spec["version"]) is int and spec["version"] == 1, "version")
    require(type(spec["source_sha256"]) is str and re.fullmatch(r"[a-f0-9]{64}", spec["source_sha256"]), "hash_format")
    require(type(spec["profile"]) is str and spec["profile"] in PROFILES, "profile")
    speed = integer(spec["speed_percent"], 75, 150)
    intervals = spec["keep_ms"]
    require(type(intervals) is list and 0 < len(intervals) <= 32, "interval_count")
    previous, total = 0, 0
    for pair in intervals:
        require(type(pair) is list and len(pair) == 2, "interval_shape")
        start = integer(pair[0], previous, source_ms)
        end = integer(pair[1], start+200, source_ms)
        previous, total = end, total + end-start
    expected = total * 100 / speed
    require(expected >= 500, "output_too_short")
    maximum = spec["max_clip_ms"]
    if maximum is not None:
        integer(maximum, 2000, MAX_INPUT_MS)
        require(math.ceil(expected / (maximum-150)) <= 64, "split_budget")
    cap = spec["captions"]
    require(type(cap) is dict and type(cap.get("mode")) is str, "captions")
    if cap["mode"] == "none":
        exact(cap, ["mode"])
    elif cap["mode"] == "provided":
        exact(cap, ["mode", "cues"])
        validate_cues(cap["cues"], math.floor(expected))
    elif cap["mode"] == "auto":
        exact(cap, ["mode", "language"])
        require(type(cap["language"]) is str and cap["language"] in LANGUAGES, "unqualified_asr_language")
    else:
        raise Refused("captions_mode")
    return expected / 1000

class Executor:
    def __init__(self, cwd):
        self.cwd = cwd
        self.end = time.monotonic() + 600
        self.env = dict(os.environ, MAKEMYCLIP_WORKSPACE=str(cwd),
                        MAKEMYCLIP_FFMPEG_PATH="/usr/bin/ffmpeg", HF_HUB_OFFLINE="1")

    def call(self, tool, *args, capture=False):
        remaining = self.end - time.monotonic()
        require(remaining > 0, "deadline")
        p = subprocess.run([tool, *map(str,args)], cwd=self.cwd, env=self.env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=True, timeout=min(180,remaining))
        return p.stdout if capture else None

    def ff(self, *args):
        return self.call("ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args)

    def clip(self, *args):
        return self.call("clip", *args, capture=True)

    def clip_file(self, *args):
        raw = json.loads(self.clip(*args))
        p = self.cwd / raw["path"]
        require(p.resolve().is_relative_to(self.cwd.resolve()), "editor_path")
        regular(p, MAX_BYTES)
        return p

    def probe(self, path):
        regular(path, MAX_BYTES)
        data = json.loads(self.call("ffprobe","-v","error","-protocol_whitelist","file",
                    "-show_entries","format=duration,format_name:stream=codec_type,codec_name,width,height,duration",
                    "-of","json",path,capture=True))
        streams = data["streams"]
        require(len(streams) == 2, "stream_count")
        vs = [s for s in streams if s["codec_type"] == "video"]
        au = [s for s in streams if s["codec_type"] == "audio"]
        require(len(vs) == len(au) == 1, "stream_types")
        v,a = vs[0],au[0]
        require(v["codec_name"]=="h264" and a["codec_name"]=="aac" and
                "mp4" in data["format"]["format_name"].split(","), "codec")
        w,h = v["width"],v["height"]
        require(0 < w <= 1920 and 0 < h <= 1920 and w*h <= 2073600, "input_dimensions")
        duration = float(data["format"]["duration"])
        require(math.isfinite(duration) and duration > 0 and
                abs(float(v["duration"])-float(a["duration"])) <= .15, "av_duration")
        return {"duration":duration,"width":w,"height":h}

    def verify(self, path, expected, dimensions, maximum=None):
        p = self.probe(path)
        require((p["width"],p["height"]) == dimensions, "output_dimensions")
        require(abs(p["duration"]-expected) <= .15, "output_duration")
        require(maximum is None or p["duration"] <= maximum, "clip_too_long")
        self.ff("-xerror","-protocol_whitelist","file","-i",path,"-f","null","-")
        return p

def auto_cues(path, language, duration_ms):
    from faster_whisper import WhisperModel
    from huggingface_hub import snapshot_download
    model_dir = snapshot_download(MODEL, revision=REVISION, local_files_only=True,
                                 allow_patterns=["config.json","model.bin","tokenizer.json","vocabulary.*","preprocessor_config.json"])
    model = WhisperModel(model_dir, device="cpu", compute_type="int8",
                         cpu_threads=2, local_files_only=True)
    segments, _ = model.transcribe(str(path),language=language,beam_size=5,
                                   condition_on_previous_text=False)
    cues, last = [], 0
    for s in segments:
        start = max(last,round(s.start*1000),0)
        end = min(duration_ms,round(s.end*1000))
        value = " ".join(s.text.split())
        if end > start and value:
            cues.append({"start_ms":start,"end_ms":end,"text":value})
            last = end
    return validate_cues(cues,duration_ms)

def run_job(root):
    # Trusted runner: exclusive, immutable job inputs, no other owner data.
    require(root.is_dir() and not root.is_symlink(), "job_directory")
    plan, source, result = root/"job.json", root/"source.mp4", root/"result"
    require(not os.path.lexists(result), "result_exists")
    regular(plan, 65536)
    regular(source, MAX_BYTES)
    spec = json.loads(plan.read_text(encoding="utf-8"), object_pairs_hook=unique)
    with tempfile.TemporaryDirectory(prefix=".media-",dir=root) as td:
        cwd = Path(td)
        x = Executor(cwd)
        src = cwd/"source.mp4"
        shutil.copyfile(source,src)
        source_hash = digest(src)
        p = x.probe(src)
        source_ms = round(p["duration"]*1000)
        require(source_ms <= MAX_INPUT_MS, "input_duration")
        expected = validate(spec,source_ms)
        require(spec["source_sha256"] == source_hash, "source_hash")
        w,h = dimensions = PROFILES[spec["profile"]]
        x.clip("timeline","new","--width",w,"--height",h,"--fps","30","--fit","cover")
        for a,b in spec["keep_ms"]:
            x.clip("timeline","add-media",src,f"{a/1000:.3f}",f"{b/1000:.3f}")
        edited = cwd/"timeline.mp4"
        x.clip("timeline","export",edited)
        x.verify(edited,expected*spec["speed_percent"]/100,dimensions)
        if spec["speed_percent"] != 100:
            edited = x.clip_file("speed",edited,str(spec["speed_percent"]/100))
        p = x.verify(edited,expected,dimensions)
        out = cwd/"publish"
        out.mkdir(mode=0o700)
        caption_mode = spec["captions"]["mode"]
        if caption_mode != "none":
            cap_ms = min(round(p["duration"]*1000),math.floor(expected*1000))
            cues = (auto_cues(edited,spec["captions"]["language"],cap_ms) if caption_mode=="auto"
                    else validate_cues(spec["captions"]["cues"],cap_ms))
            srt = "\n".join(f"{i}\n{timestamp(c['start_ms'])} --> {timestamp(c['end_ms'])}\n{c['text']}\n"
                            for i,c in enumerate(cues,1))
            (out/"captions.srt").write_text(srt,encoding="utf-8")
            native = [{"startSec":c["start_ms"]/1000,"endSec":c["end_ms"]/1000,"text":c["text"]} for c in cues]
            edited = x.clip_file("add_captions",edited,json.dumps(native,ensure_ascii=False))
        master = out/"video.mp4"
        shutil.copyfile(edited,master)
        final = x.verify(master,expected,dimensions)
        artifacts = [{"name":master.name,**final}]
        if caption_mode != "none":
            artifacts.append({"name":"captions.srt"})
        maximum = spec["max_clip_ms"]
        if maximum is not None:
            duration = final["duration"]
            count = math.ceil(duration / (maximum/1000-.15))
            require(count <= 64,"split_budget")
            for i in range(count):
                begin,end = duration*i/count,duration*(i+1)/count
                part = out/f"part-{i+1:03}.mp4"
                x.ff("-ss",f"{begin:.6f}","-protocol_whitelist","file","-i",master,
                     "-t",f"{end-begin:.6f}","-map","0:v:0","-map","0:a:0","-c:v","libx264",
                     "-preset","veryfast","-threads","2","-c:a","aac","-movflags","+faststart",part)
                artifacts.append({"name":part.name,**x.verify(part,end-begin,dimensions,maximum/1000)})
        for a in artifacts:
            path = out/a["name"]
            a["bytes"] = regular(path,MAX_BYTES)
            a["sha256"] = digest(path)
        require(digest(source)==source_hash,"source_changed")
        require(sum(a["bytes"] for a in artifacts) <= 256*1024*1024,"output_budget")
        receipt = {"version":1,"status":"verified","source_sha256":source_hash,"files":artifacts,
                   "caption_mode":caption_mode,"asr_model":MODEL if caption_mode=="auto" else None,
                   "asr_revision":REVISION if caption_mode=="auto" else None}
        (out/"receipt.json").write_text(json.dumps(receipt,indent=2),encoding="utf-8")
        require(not os.path.lexists(result),"result_exists")
        out.rename(result)
        return receipt

def main():
    try:
        require(len(sys.argv)==2,"usage")
        receipt = run_job(Path(sys.argv[1]).absolute())
        print(json.dumps({"status":receipt["status"],"file_count":len(receipt["files"])}))
    except Refused as exc:
        print(json.dumps({"status":"refused","code":str(exc)}))
        return 2
    except Exception as exc:
        print(json.dumps({"status":"failed","error":type(exc).__name__}))
        return 1
    return 0

if __name__=="__main__":
    sys.exit(main())
