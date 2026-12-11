"""Synthetic frame-local controller. Not a Klučnik implementation or production API."""
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager

from media_job import digest, require, Refused, MAX_BYTES

def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)

def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()

class Frame:
    def __init__(self, directory, clock=time.monotonic):
        self.root = directory
        directory.mkdir(mode=0o700)
        self.blobs = directory/"blobs"
        self.blobs.mkdir(mode=0o700)
        self.db = directory/"jobs.sqlite"
        self.clock = clock
        with self.tx() as c:
            c.execute("CREATE TABLE grants (actor TEXT, project TEXT, PRIMARY KEY(actor,project))")
            c.execute("CREATE TABLE objects (ref TEXT PRIMARY KEY, project TEXT, hash TEXT, size INTEGER)")
            c.execute("""CREATE TABLE jobs (id TEXT PRIMARY KEY, project TEXT, actor TEXT, request TEXT,
                      fingerprint TEXT, source TEXT, plan TEXT, state TEXT, lease TEXT, expires REAL,
                      runner TEXT, result TEXT, UNIQUE(project,actor,request))""")
            c.execute("CREATE TABLE runners (id TEXT PRIMARY KEY)")
    @contextmanager
    def tx(self):
        c = sqlite3.connect(self.db, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    # Trusted fixture administration, not caller-facing operations.
    def grant(self, actor, project):
        with self.tx() as c:
            c.execute("INSERT INTO grants VALUES (?,?)", (actor,project))
    def revoke(self, actor, project):
        with self.tx() as c:
            c.execute("DELETE FROM grants WHERE actor=? AND project=?", (actor,project))
    def register_runner(self, runner):
        with self.tx() as c:
            c.execute("INSERT INTO runners VALUES (?)", (runner,))
    def allowed(self,c,actor,project):
        require(c.execute("SELECT 1 FROM grants WHERE actor=? AND project=?",(actor,project)).fetchone(),"not_found")
    def runner_allowed(self,c,runner):
        require(c.execute("SELECT 1 FROM runners WHERE id=?",(runner,)).fetchone(),"not_found")
    def obj(self,c,project,ref):
        row=c.execute("SELECT * FROM objects WHERE project=? AND ref=?",(project,ref)).fetchone()
        require(row is not None,"not_found")
        return row
    def job(self,c,project,jid):
        row=c.execute("SELECT * FROM jobs WHERE project=? AND id=?",(project,jid)).fetchone()
        require(row is not None,"not_found")
        return row
    def put(self,c,project,data):
        require(type(data) is bytes and 0<len(data)<=MAX_BYTES,"object_size")
        sha=hashlib.sha256(data).hexdigest()
        path=self.blobs/sha
        if not path.exists():
            with path.open("xb") as f:
                f.write(data)
        require(digest(path)==sha,"object_corrupt")
        ref=secrets.token_hex(24)
        c.execute("INSERT INTO objects VALUES (?,?,?,?)",(ref,project,sha,len(data)))
        return ref
    def read(self,row):
        data=(self.blobs/row["hash"]).read_bytes()
        require(len(data)==row["size"] and hashlib.sha256(data).hexdigest()==row["hash"],"object_corrupt")
        return data
    def ingest(self,actor,project,data):
        with self.tx() as c:
            self.allowed(c,actor,project)
            return self.put(c,project,data)
    def download(self,actor,project,ref):
        with self.tx() as c:
            self.allowed(c,actor,project)
            return self.read(self.obj(c,project,ref))
    def submit(self,actor,project,request,source,plan):
        # The authenticated actor/project comes from the test harness, never from the plan.
        require(type(request) is str and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}",request),"request_id")
        require(type(plan) is dict,"plan")
        spec=encode(plan)
        require(len(spec.encode())<=65536,"plan_size")
        fingerprint=token_hash(encode([source,plan]))
        with self.tx() as c:
            self.allowed(c,actor,project)
            obj=self.obj(c,project,source)
            require(plan.get("source_sha256")==obj["hash"],"source_hash")
            prior=c.execute("SELECT id,fingerprint FROM jobs WHERE project=? AND actor=? AND request=?",
                            (project,actor,request)).fetchone()
            if prior:
                require(prior["fingerprint"]==fingerprint,"request_conflict")
                return prior["id"]
            active=c.execute("SELECT count(*) FROM jobs WHERE state IN ('queued','running')").fetchone()[0]
            require(active<4,"queue_limit")
            jid=secrets.token_hex(24)
            c.execute("""INSERT INTO jobs(id,project,actor,request,fingerprint,source,plan,state)
                      VALUES (?,?,?,?,?,?,?,'queued')""",(jid,project,actor,request,fingerprint,source,spec))
            return jid
    def status(self,actor,project,jid):
        with self.tx() as c:
            self.allowed(c,actor,project)
            row=self.job(c,project,jid)
            return row["state"]
    def cancel(self,actor,project,jid):
        with self.tx() as c:
            self.allowed(c,actor,project)
            row=self.job(c,project,jid)
            require(row["state"] in ("queued","running"),"not_active")
            c.execute("UPDATE jobs SET state='cancelled',lease=NULL WHERE id=?",(jid,))
    def claim(self,runner,project,jid,seconds=300):
        require(type(seconds) is int and 0<seconds<=600,"lease_duration")
        with self.tx() as c:
            self.runner_allowed(c,runner)
            row=self.job(c,project,jid)
            self.allowed(c,row["actor"],project)
            require(row["state"]=="queued","not_queued")
            lease=secrets.token_urlsafe(32)
            c.execute("UPDATE jobs SET state='running',lease=?,expires=?,runner=? WHERE id=?",
                      (token_hash(lease),self.clock()+seconds,runner,jid))
            return lease
    def leased(self,c,runner,project,jid,lease):
        self.runner_allowed(c,runner)
        row=self.job(c,project,jid)
        self.allowed(c,row["actor"],project)
        require(row["state"]=="running" and row["runner"]==runner and
                row["lease"]==token_hash(lease) and self.clock()<row["expires"],"lease_invalid")
        return row
    def material(self,runner,project,jid,lease):
        with self.tx() as c:
            row=self.leased(c,runner,project,jid,lease)
            return self.read(self.obj(c,project,row["source"])),row["plan"]
    def fail(self,runner,project,jid,lease):
        with self.tx() as c:
            self.leased(c,runner,project,jid,lease)
            c.execute("UPDATE jobs SET state='failed',lease=NULL WHERE id=?",(jid,))
    def reap(self):
        # Trusted clock maintenance, not caller supplied.
        with self.tx() as c:
            c.execute("""UPDATE jobs SET state='failed',lease=NULL WHERE state='running'
                      AND (expires<=? OR NOT EXISTS (SELECT 1 FROM grants g
                      WHERE g.actor=jobs.actor AND g.project=jobs.project))""",(self.clock(),))
    def complete(self,runner,project,jid,lease,receipt,files):
        with self.tx() as c:
            row=self.leased(c,runner,project,jid,lease)
            source=self.obj(c,project,row["source"])
            require(type(receipt) is dict and receipt.get("version")==1 and receipt.get("status")=="verified"
                    and receipt.get("source_sha256")==source["hash"],"receipt")
            entries=receipt.get("files")
            require(type(entries) is list and 1<=len(entries)<=66,"receipt_files")
            names=[a.get("name") for a in entries]
            require(all(type(n) is str and re.fullmatch(r"video\.mp4|captions\.srt|part-[0-9]{3}\.mp4",n) for n in names)
                    and len(set(names))==len(names) and "video.mp4" in names and set(files)==set(names),"receipt_names")
            spec=json.loads(row["plan"])
            require(("captions.srt" in names)==(spec["captions"]["mode"]!="none")
                    and any(n.startswith("part-") for n in names)==(spec["max_clip_ms"] is not None),"receipt_shape")
            total=0
            for a in entries:
                data=files[a["name"]]
                require(type(data) is bytes and len(data)==a.get("bytes") and 0<len(data)<=MAX_BYTES and
                        hashlib.sha256(data).hexdigest()==a.get("sha256"),"receipt_hash")
                total+=len(data)
            require(total<=256*1024*1024,"output_budget")
            # Trusted offline adapter verifies technical properties; controller verifies identity and bytes.
            refs={name:self.put(c,project,files[name]) for name in names}
            refs["receipt.json"]=self.put(c,project,encode(receipt).encode())
            c.execute("UPDATE jobs SET state='verified',lease=NULL,result=? WHERE id=?",(encode(refs),jid))
    def result(self,actor,project,jid):
        with self.tx() as c:
            self.allowed(c,actor,project)
            row=self.job(c,project,jid)
            require(row["state"]=="verified","not_ready")
            return json.loads(row["result"])
