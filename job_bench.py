"""End-to-end tests on generated media in offline Docker."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path
import shutil
import numpy as np
from media_job import digest, run_job, Executor
from montage_bench import fixture, identities, EXPECTED
from bench import ff, verify

def plan(root, **kw):
    d = {"version":1,"source_sha256":digest(root/"source.mp4"),"keep_ms":[[1366,3833],[6233,9800]],
         "speed_percent":100,"profile":"vertical","captions":{"mode":"none"},"max_clip_ms":None}
    d.update(kw)
    (root/"job.json").write_text(json.dumps(d),encoding="utf-8")
    return d

def refused(root, code):
    p = subprocess.run([sys.executable,"/opt/media/media_job.py",str(root)],capture_output=True,text=True,timeout=60)
    d = json.loads(p.stdout)
    assert p.returncode==2 and d=={"status":"refused","code":code},d
    assert not (root/"result").exists()

def pitch(path):
    raw = subprocess.check_output(["ffmpeg","-v","error","-i",str(path),"-vn","-ac","1","-ar","16000","-f","f32le","-"])
    values = np.frombuffer(raw,dtype="<f4")[4000:20000]
    power = abs(np.fft.rfft(values*np.hanning(len(values))))
    peak = np.argmax(power)*16000/len(values)
    assert abs(peak-440) <= 5, peak
    return round(peak,1)

def main():
    with tempfile.TemporaryDirectory(prefix="job-test-") as td:
        root=Path(td)
        fixture(root)
        original=digest(root/"source.mp4")
        plan(root, speed_percent=151)
        refused(root,"invalid_integer")
        plan(root, keep_ms=[[1000,4000],[3000,5000]])
        refused(root,"invalid_integer")
        plan(root, source_sha256="0"*64)
        refused(root,"source_hash")
        plan(root, input_url="https://invalid.invalid/owner.mp4")
        refused(root,"invalid_fields")
        plan(root, captions={"mode":"auto","language":"be"})
        refused(root,"unqualified_asr_language")
        plan(root, captions={"mode":"provided","cues":[{"start_ms":0,"end_ms":1000,"text":"{bad}"}]})
        refused(root,"invalid_caption_text")
        plan(root)
        p=root/"job.json"
        p.write_text(p.read_text().replace('"version": 1','"version": 1, "version": 1'))
        refused(root,"duplicate_key")
        plan(root)
        receipt=run_job(root)
        master=root/"result/video.mp4"
        verify(root,master,181/30,(360,640))
        assert identities(root,master)==EXPECTED
        p=subprocess.run([sys.executable,"/opt/media/media_job.py",str(root)],capture_output=True,text=True,timeout=30)
        assert p.returncode==2 and json.loads(p.stdout)["code"]=="result_exists"
        clean_hash=digest(master)
        shutil.rmtree(root/"result")
        plan(root,speed_percent=115,max_clip_ms=3000,
             captions={"mode":"provided","cues":[{"start_ms":200,"end_ms":1200,"text":"Test napisów"},
                 {"start_ms":2000,"end_ms":3000,"text":"Тэст субцітраў"}]})
        receipt=run_job(root)
        master=root/"result/video.mp4"
        verify(root,master,181/30/1.15,(360,640))
        assert digest(master)!=clean_hash
        frequency=pitch(master)
        assert (root/"result/captions.srt").read_text().count("-->")==2
        parts=[a for a in receipt["files"] if a["name"].startswith("part-")]
        assert len(parts)==2 and all(a["duration"]<=3 for a in parts),parts
        assert abs(sum(a["duration"] for a in parts)-181/30/1.15)<=.3
        for a in receipt["files"]:
            assert digest(root/"result"/a["name"])==a["sha256"]
        assert digest(root/"source.mp4")==original
        shutil.rmtree(root/"result")
        (root/"source.mp4").rename(root/"original.mp4")
        (root/"source.mp4").symlink_to(root/"original.mp4")
        refused(root,"not_regular_file")
        (root/"source.mp4").unlink()
        subprocess.run(["espeak-ng","-v","en","-s","145","-w",str(root/"speech.wav"),
                        "Today we are testing a simple video editor. The final video has subtitles."],check=True)
        ff(root,"-f","lavfi","-i","testsrc2=size=320x180:rate=30","-i","speech.wav",
           "-shortest","-c:v","libx264","-pix_fmt","yuv420p","-c:a","aac","source.mp4")
        duration=Executor(root).probe(root/"source.mp4")["duration"]
        plan(root,keep_ms=[[0,int(duration*1000)-100]],captions={"mode":"auto","language":"en"})
        auto=run_job(root)
        assert auto["caption_mode"]=="auto" and auto["asr_revision"]
        assert "-->" in (root/"result/captions.srt").read_text()
        print(json.dumps({"contract":"verified","frames":181,"bounded_parts":len(parts),
                          "pitch_hz":frequency,"negative_cases":9,"auto_caption":True}))

if __name__=="__main__":
    main()
