import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

def run(args, cwd, capture=False):
    started = time.monotonic()
    p = subprocess.run(args, cwd=cwd, check=True, text=True,
                       stdout=subprocess.PIPE if capture else None, timeout=300)
    print(json.dumps({"command": args[0], "seconds": round(time.monotonic()-started, 3)}), flush=True)
    return p.stdout if capture else None

def ff(cwd, *args):
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], cwd)

def verify(cwd, path, duration, dimensions):
    p = json.loads(run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)], cwd, True))
    v = next(s for s in p["streams"] if s["codec_type"] == "video")
    a = next(s for s in p["streams"] if s["codec_type"] == "audio")
    actual = float(p["format"]["duration"])
    assert abs(actual-duration) <= .15, (actual, duration)
    assert (v["width"], v["height"]) == dimensions
    assert abs(float(a["duration"])-float(v["duration"])) <= .15
    ff(cwd, "-xerror", "-i", str(path), "-f", "null", "-")
    print(json.dumps({"file": str(path), "duration": actual, "dimensions": dimensions, "verified": True}))

def main():
    mode = sys.argv[1]
    with tempfile.TemporaryDirectory(prefix="media-bench-") as temp:
        cwd = Path(temp)
        ff(cwd, "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "12", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "30", "-keyint_min", "30", "-sc_threshold", "0", "-c:a", "aac", "source.mp4")
        source = cwd / "source.mp4"
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        if mode == "baseline":
            filters = "[0:v]trim=1:4,setpts=PTS-STARTPTS[v0];[0:a]atrim=1:4,asetpts=PTS-STARTPTS[a0];[0:v]trim=6:10,setpts=PTS-STARTPTS[v1];[0:a]atrim=6:10,asetpts=PTS-STARTPTS[a1];[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a];[v]setpts=PTS/1.15,crop=202:360,scale=360:640,fps=30[outv];[a]atempo=1.15[outa]"
            ff(cwd, "-i", "source.mp4", "-filter_complex", filters, "-map", "[outv]", "-map", "[outa]", "-c:v", "libx264", "-c:a", "aac", "out.mp4")
            verify(cwd, "out.mp4", 7/1.15, (360,640))
        elif mode == "makemyclip":
            os.environ["MAKEMYCLIP_WORKSPACE"] = str(cwd)
            print(run(["clip", "ingest", str(source)], cwd, True))
            for start,end in [(1,4),(6,10)]:
                result = json.loads(run(["clip", "trim", str(source), str(start), str(end)], cwd, True))
                path = Path(result["path"])
                assert path.resolve().is_relative_to(cwd.resolve())
                verify(cwd, path, end-start, (640,360))
        elif mode == "cutscene":
            cmd = ["uv", "run", "--project", os.environ["CUTSCENE_PROJECT"], "cutscene"]
            print(run(cmd+["probe", "."], cwd, True))
            edl = {"schema":"edl/1","title":"Synthetic cut","timeline":{"fps":"30/1","width":360,"height":640},"renditions":[{"id":"vertical","width":360,"height":640}],"sources":{"source":{"path":"source.mp4"}},"video":[{"id":"a","kind":"clip","source":"source","in":1,"out":4,"audio":"ambience"},{"id":"b","kind":"clip","source":"source","in":6,"out":10,"audio":"ambience"}]}
            (cwd/"edl.json").write_text(json.dumps(edl))
            v = json.loads(run(cmd+["validate","edl.json"],cwd,True))
            assert v["status"]=="ok" and v["result"]["ok"],v
            r = json.loads(run(cmd+["render","edl.json","--out-dir","out/test","--no-draft"],cwd,True))
            assert r["status"]=="ok",r
            outputs = r["result"]["files"]
            assert len(outputs)==1,outputs
            verify(cwd, outputs[0]["path"], 7, (360,640))
        else:
            raise ValueError(mode)
        assert hashlib.sha256(source.read_bytes()).hexdigest()==digest
        print("Source unchanged")
if __name__ == "__main__":
    main()
