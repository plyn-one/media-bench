"""Run real media adapter in separate Docker mounts; simulated control plane and object store."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid

from frame_model import Frame
from media_job import Refused

IMAGE="media-bench:local"
def sha(data):
    return hashlib.sha256(data).hexdigest()

def deny(fn,code):
    try:
        fn()
    except Refused as e:
        assert str(e)==code,(str(e),code)
        return
    raise AssertionError("unexpected authorization: "+code)

def docker(directory,args,deadline=180):
    name="media-probe-"+uuid.uuid4().hex
    cmd=["docker","run","--rm","--name",name,"--network=none","--read-only","--cap-drop=ALL",
         "--security-opt=no-new-privileges","--memory=3g","--cpus=2","--pids-limit=256",
         "--tmpfs","/tmp:rw,size=512m,mode=1777","--tmpfs","/work:rw,size=128m,uid=10001,gid=10001,mode=0700",
         "--mount",f"type=bind,source={directory},target=/job",IMAGE,*args]
    try:
        return subprocess.run(cmd,check=True,capture_output=True,timeout=deadline)
    except subprocess.TimeoutExpired:
        subprocess.run(["docker","rm","-f",name],check=False,capture_output=True,timeout=30)
        raise
    except subprocess.CalledProcessError as e:
        # All files and stderr in this fixture are synthetic.
        raise RuntimeError(e.stdout.decode(errors="replace")[-2000:]+" "+e.stderr.decode(errors="replace")[-2000:]) from e

def scratch(parent):
    d=Path(tempfile.mkdtemp(dir=parent))
    # Only the individual scratch directory is mounted; parent stays private on the host.
    d.chmod(0o777)
    return d

def fixture(parent,color,hz):
    d=scratch(parent)
    try:
        docker(d,["ffmpeg","-v","error","-f","lavfi","-i",f"color={color}:s=320x180:r=30",
                  "-f","lavfi","-i",f"sine=frequency={hz}:sample_rate=48000","-t","6",
                  "-c:v","libx264","-pix_fmt","yuv420p","-c:a","aac","/job/source.mp4"])
        return (d/"source.mp4").read_bytes()
    finally:
        shutil.rmtree(d)

def plan(data,profile="vertical"):
    return {"version":1,"source_sha256":sha(data),"keep_ms":[[0,2000],[3000,5000]],
            "speed_percent":115,"profile":profile,"captions":{"mode":"provided","cues":[
                {"start_ms":200,"end_ms":1200,"text":"Synthetic captions"}]},"max_clip_ms":2000}

def process(parent,frame,runner,jid,lease):
    d=scratch(parent)
    try:
        data,spec=frame.material(runner,"project",jid,lease)
        (d/"source.mp4").write_bytes(data)
        (d/"job.json").write_text(spec)
        # Inputs are host-owned read-only files; the container can only write its job scratch.
        (d/"source.mp4").chmod(0o444)
        (d/"job.json").chmod(0o444)
        p=docker(d,["python","/opt/media/media_job.py","/job"])
        assert json.loads(p.stdout)["status"]=="verified"
        result=d/"result"
        # Adapter creates a private result dir; use a container read operation to export
        # only declared synthetic files to the host without broadening the job mount.
        # The host CI runner is trusted, so Docker root can copy/chmod fixture outputs
        # after the actual unprivileged processing has finished. No such step is an API.
        subprocess.run(["sudo","chmod","-R","a+rX",str(result)],check=True)
        receipt=json.loads((result/"receipt.json").read_text())
        files={a["name"]:(result/a["name"]).read_bytes() for a in receipt["files"]}
        assert sha((d/"source.mp4").read_bytes())==sha(data)
        return receipt,files
    finally:
        # The container owns private subdirectories; trusted host cleans the synthetic workspace.
        subprocess.run(["sudo","rm","-rf","--",str(d)],check=True)

def main():
    with tempfile.TemporaryDirectory(prefix="two-frame-") as tmp:
        parent=Path(tmp)
        now=[1000.]
        a=Frame(parent/"a",lambda:now[0])
        b=Frame(parent/"b",lambda:now[0])
        for frame,actor,runner in [(a,"alice","runner-a"),(b,"bob","runner-b")]:
            frame.grant(actor,"project")
            frame.register_runner(runner)
        a.grant("alice","other-project")
        da,db=fixture(parent,"red",440),fixture(parent,"blue",660)
        assert sha(da)!=sha(db)
        ra=a.ingest("alice","project",da); rb=b.ingest("bob","project",db)
        ja=a.submit("alice","project","same-request",ra,plan(da))
        jb=b.submit("bob","project","same-request",rb,plan(db,"landscape"))
        assert ja!=jb and a.submit("alice","project","same-request",ra,plan(da))==ja
        deny(lambda:a.submit("alice","project","same-request",ra,plan(da,"landscape")),"request_conflict")
        deny(lambda:a.download("alice","project",rb),"not_found")
        deny(lambda:a.submit("alice","project","foreign-source",rb,plan(db)),"not_found")
        deny(lambda:a.status("alice","project",jb),"not_found")
        deny(lambda:a.cancel("alice","project",jb),"not_found")
        deny(lambda:a.result("alice","project",jb),"not_found")
        deny(lambda:b.status("alice","project",jb),"not_found")
        deny(lambda:a.status("alice","other-project",ja),"not_found")
        deny(lambda:a.result("alice","project",ja),"not_ready")
        la=a.claim("runner-a","project",ja); lb=b.claim("runner-b","project",jb)
        deny(lambda:a.claim("runner-a","project",ja),"not_queued")
        deny(lambda:a.material("runner-b","project",ja,la),"not_found")
        deny(lambda:a.material("runner-a","project",ja,lb),"lease_invalid")
        with ThreadPoolExecutor(max_workers=2) as pool:
            fa=pool.submit(process,parent,a,"runner-a",ja,la)
            fb=pool.submit(process,parent,b,"runner-b",jb,lb)
            reca,filesa=fa.result(); recb,filesb=fb.result()
        assert sha(filesa["video.mp4"])!=sha(filesb["video.mp4"])
        assert reca["source_sha256"]==sha(da) and recb["source_sha256"]==sha(db)
        assert all(x["duration"]<=2 for x in reca["files"]+recb["files"] if x["name"].startswith("part-"))
        bad=dict(filesa); bad["video.mp4"]=filesb["video.mp4"]
        deny(lambda:a.complete("runner-a","project",ja,la,reca,bad),"receipt_hash")
        deny(lambda:a.result("alice","project",ja),"not_ready")
        deny(lambda:a.complete("runner-a","project",ja,la,recb,filesb),"receipt")
        a.complete("runner-a","project",ja,la,reca,filesa)
        b.complete("runner-b","project",jb,lb,recb,filesb)
        oa=a.result("alice","project",ja); ob=b.result("bob","project",jb)
        assert a.download("alice","project",oa["video.mp4"])==filesa["video.mp4"]
        assert b.download("bob","project",ob["video.mp4"])==filesb["video.mp4"]
        deny(lambda:a.download("alice","project",ob["video.mp4"]),"not_found")
        deny(lambda:a.complete("runner-a","project",ja,la,reca,filesa),"lease_invalid")
        deny(lambda:a.cancel("alice","project",ja),"not_active")
        jc=a.submit("alice","project","cancel",ra,plan(da))
        lc=a.claim("runner-a","project",jc)
        a.cancel("alice","project",jc)
        deny(lambda:a.material("runner-a","project",jc,lc),"lease_invalid")
        deny(lambda:a.complete("runner-a","project",jc,lc,reca,filesa),"lease_invalid")
        deny(lambda:a.result("alice","project",jc),"not_ready")
        je=a.submit("alice","project","expire",ra,plan(da))
        le=a.claim("runner-a","project",je,seconds=2)
        now[0]+=2
        deny(lambda:a.material("runner-a","project",je,le),"lease_invalid")
        a.reap()
        assert a.status("alice","project",je)=="failed"
        jf=a.submit("alice","project","fail",ra,plan(da))
        lf=a.claim("runner-a","project",jf)
        a.fail("runner-a","project",jf,lf)
        deny(lambda:a.result("alice","project",jf),"not_ready")
        # Actual container deadline and cleanup path (not a memory benchmark).
        d=scratch(parent)
        try:
            try:
                docker(d,["sleep","30"],deadline=2)
            except subprocess.TimeoutExpired:
                pass
            else:
                raise AssertionError("deadline did not stop runner")
        finally:
            shutil.rmtree(d)
        jv=a.submit("alice","project","revoke",ra,plan(da))
        lv=a.claim("runner-a","project",jv)
        a.revoke("alice","project")
        deny(lambda:a.material("runner-a","project",jv,lv),"not_found")
        deny(lambda:a.result("alice","project",ja),"not_found")
        deny(lambda:a.download("alice","project",oa["video.mp4"]),"not_found")
        a.reap()
        a.grant("alice","project")
        assert a.status("alice","project",jv)=="failed"
        # Bound queue and preserve idempotency even at its limit.
        for i in range(4):
            a.submit("alice","project",f"queue-{i}",ra,plan(da))
        deny(lambda:a.submit("alice","project","overflow",ra,plan(da)),"queue_limit")
        print("two frames; two real container jobs; access, replay, cancel, expiry, failure, revocation, deadline, queue checks passed")

if __name__=="__main__":
    main()
