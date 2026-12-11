"""Independent frame-identity comparison. Synthetic public input only."""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from bench import ff, run, verify

WIDTH, HEIGHT, FPS = 320, 180, 30
CUTS = [(41,115), (187,294)]
EXPECTED = [i for start,end in CUTS for i in range(start,end)]
DURATION = len(EXPECTED) / FPS
SHAPE = (180,320)
SPEED = 1.15

def fixture(cwd):
    # Nine central binary cells encode the source frame number (0..359).
    # All cells survive a centered 9:16 crop and ordinary lossy encoding.
    with (cwd/"frames.raw").open("wb") as file:
        for index in range(360):
            frame = bytearray([32]) * (WIDTH * HEIGHT)
            for bit in range(9):
                x = 124 + (bit % 3) * 24
                y = 54 + (bit // 3) * 24
                value = bytes([235 if index & (1 << bit) else 16]) * 22
                for yy in range(y, y+22):
                    frame[yy*WIDTH+x:yy*WIDTH+x+22] = value
            file.write(frame)
    ff(cwd, "-f", "rawvideo", "-pixel_format", "gray", "-video_size", "320x180", "-framerate", "30",
       "-i", "frames.raw", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "12",
       "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "30", "-keyint_min", "30", "-sc_threshold", "0",
       "-c:a", "aac", "source.mp4")
    (cwd/"frames.raw").unlink()

def identities(cwd, name):
    # Use direct decoding, not the editor's timeline claims.
    p = subprocess.run(["ffmpeg","-v","error","-i",str(name),"-an","-vf","scale=90:160,format=gray",
                        "-f","rawvideo","-pix_fmt","gray","-"],cwd=cwd,check=True,stdout=subprocess.PIPE,timeout=120)
    data, size = p.stdout, 90*160
    assert len(data) % size == 0
    return [sum((1<<bit) for bit in range(9) if data[offset+(59+(bit//3)*21)*90+22+(bit%3)*21] > 128)
            for offset in range(0,len(data),size)]

def metrics(ids):
    return {"frames":len(ids), "wrong":sum(a!=b for a,b in zip(ids,EXPECTED))+abs(len(ids)-len(EXPECTED)),
            "edges":[ids[0],ids[-1]] if ids else []}

def clip(cwd,*args):
    return run(["clip", *map(str,args)], cwd, True)

def clip_file(cwd,*args):
    path = Path(json.loads(clip(cwd,*args))["path"])
    assert path.resolve().is_relative_to(cwd.resolve())
    assert path.is_file()
    return path

def main():
    with tempfile.TemporaryDirectory(prefix="montage-bench-") as temp:
        cwd = Path(temp)
        fixture(cwd)
        source = cwd/"source.mp4"
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        start = time.monotonic()
        filters = (
            "[0:v]trim=start_frame=41:end_frame=115,setpts=PTS-STARTPTS[v0];"
            "[0:v]trim=start_frame=187:end_frame=294,setpts=PTS-STARTPTS[v1];"
            f"[0:a]atrim={41/FPS}:{115/FPS},asetpts=PTS-STARTPTS[a0];"
            f"[0:a]atrim={187/FPS}:{294/FPS},asetpts=PTS-STARTPTS[a1];"
            "[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a];"
            "[v]crop=100:180,scale=180:320[outv]"
        )
        ff(cwd,"-i","source.mp4","-filter_complex",filters,"-map","[outv]","-map","[a]","-c:v","libx264","-c:a","aac","reference.mp4")
        verify(cwd,"reference.mp4",DURATION,SHAPE)
        reference = metrics(identities(cwd,"reference.mp4"))
        assert reference["wrong"] == 0, reference
        reference["seconds"] = round(time.monotonic()-start,2)
        os.environ["MAKEMYCLIP_WORKSPACE"] = str(cwd)
        os.environ["MAKEMYCLIP_FFMPEG_PATH"] = shutil.which("ffmpeg")
        result = {"status":"not-run"}
        step = "timeline-new"
        start = time.monotonic()
        try:
            print(clip(cwd,"timeline","new","--width","180","--height","320","--fps","30","--fit","cover"))
            step = "timeline-add"
            for a,b in CUTS:
                print(clip(cwd,"timeline","add-media",source,f"{a/FPS:.9f}",f"{b/FPS:.9f}"))
            step = "timeline-export"
            print(clip(cwd,"timeline","export",cwd/"timeline.mp4"))
            verify(cwd,"timeline.mp4",DURATION,SHAPE)
            result = metrics(identities(cwd,"timeline.mp4"))
            result["montage_seconds"] = round(time.monotonic()-start,2)
            step = "speed"
            accelerated = clip_file(cwd,"speed",cwd/"timeline.mp4","1.15")
            verify(cwd,accelerated,DURATION/SPEED,SHAPE)
            step = "captions"
            cues = [{"text":"Test napisów","startSec":.2,"endSec":1.2},
                    {"text":"Тэст субцітраў","startSec":2.0,"endSec":3.0}]
            captioned = clip_file(cwd,"add_captions",accelerated,json.dumps(cues,ensure_ascii=False))
            verify(cwd,captioned,DURATION/SPEED,SHAPE)
            result["status"] = "completed"
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, AssertionError, KeyError, ValueError, OSError) as exc:
            # Candidate failures are evidence, not successful editing.
            result["status"] = "failed"
            result["stage"] = step
            result["error"] = type(exc).__name__
        result["total_seconds"] = round(time.monotonic()-start,2)
        assert hashlib.sha256(source.read_bytes()).hexdigest() == digest
        report = {"reference":reference,"makemyclip":result,"expected_frames":len(EXPECTED)}
        print(json.dumps(report),flush=True)
        Path("montage-report.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
        if os.getenv("GITHUB_OUTPUT"):
            detail = f"FFmpeg {reference['wrong']}/{len(EXPECTED)} wrong"
            detail += f"; MakeMyClip {result['status']}"
            if "wrong" in result:
                detail += f" {result['wrong']} wrong, {result['frames']} frames"
            if "stage" in result:
                detail += f" {result['stage']} {result['error']}"
            with open(os.environ["GITHUB_OUTPUT"],"a") as out:
                out.write("result="+detail+"\n")

if __name__ == "__main__":
    main()
