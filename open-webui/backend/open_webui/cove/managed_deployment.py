"""Approval-gated managed build and private publication; never execute proposal shell strings."""
from __future__ import annotations
import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit
import ipaddress
from .deploy_requests import verified_handoff, MAX_BYTES, MAX_FILES, MAX_FILE_BYTES
from .paths import clean_relative_path
from .host_diagnostics import permitted as diagnostics_permitted

ENABLE="COVE_ENABLE_MANAGED_DEPLOYMENT"
MAX_RELEASE=150*1024*1024
MAX_ARTIFACT_FILES=20000
MAX_LINE=1500000
BUILD_SECONDS=420
APP_TTL=8*3600
TICKET_TTL=600
BOOTSTRAP=Path(__file__).with_name("managed_deployment_child.py")
SAFE_ENV={"PATH":"/usr/bin:/bin","HOME":"/nonexistent","LC_ALL":"C","PYTHONDONTWRITEBYTECODE":"1"}
REQUIREMENT=re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?:\[[A-Za-z0-9_,.-]+\])?(?:==[A-Za-z0-9_.+-]+)?$")
# Scope v1 to a curated wheelhouse and fixed runtime. Never execute plan strings.
ALLOWED_PY={"fastapi","uvicorn","sqlmodel","psutil","httpx","pydantic","starlette","pytest","jinja2","python-multipart","requests","sqlalchemy","aiofiles","pandas","numpy"}

def private_origin(value):
    if not re.fullmatch(r"https://(?:[0-9.]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?/?",value):
        raise ValueError("Private HTTPS origin must be an exact IP origin")
    u=urlsplit(value)
    if u.port is not None and not 1<=u.port<=65535:raise ValueError("Invalid private HTTPS port")
    if u.scheme!="https" or u.username or u.password or u.path not in ("","/") or u.query or u.fragment:
        raise ValueError("Managed deployment needs a configured private HTTPS Cove origin")
    try:addr=ipaddress.ip_address(u.hostname or "")
    except ValueError:raise ValueError("Managed deployment origin must use a private LAN IP") from None
    if not (addr.is_private or addr.is_loopback) or addr.is_unspecified or addr.is_multicast:
        raise ValueError("Managed deployment origin must be private")
    return value.rstrip("/")

def deployed_config():
    if os.environ.get(ENABLE)!="1" or not sys.platform.startswith("linux") or not hasattr(os,"geteuid") or os.geteuid()==0:
        raise ValueError("Managed deployment is disabled on this host")
    paths={}
    for k in ("TOOL_ROOT","WHEELHOUSE","NPM_CACHE"):
        value=os.environ.get("COVE_DEPLOY_"+k,"")
        if not value:raise ValueError("Managed dependency/tool cache has not been provisioned")
        p=Path(value)
        if p.is_symlink() or not p.is_dir() or not p.is_absolute():
            raise ValueError("Managed deployment tool/cache path is unavailable")
        # Host provisioning, never a project-controlled mount. Operator owns read-only stores.
        resolved=p.resolve()
        if resolved.stat().st_mode & 0o022:
            raise ValueError("Managed cache directories must not be group/world writable")
        paths[k]=resolved
    if not (paths["TOOL_ROOT"]/"bin/python").is_file() or not shutil.which("bwrap") or not shutil.which("systemd-run") or not BOOTSTRAP.is_file():
        raise ValueError("Managed Python tooling or bubblewrap is unavailable")
    # Require an operator-provisioned per-user systemd manager. Never run unbounded when unavailable.
    bus=Path(f"/run/user/{os.geteuid()}/bus")
    if not bus.is_socket():raise ValueError("Managed deployment needs a dedicated user systemd manager for resource limits")
    return {**paths,"origin":private_origin(os.environ.get("COVE_DEPLOY_PUBLIC_ORIGIN",""))}

def available():
    try:deployed_config();return True
    except (OSError,ValueError):return False

def validate_recipe(source,plan):
    runtime=plan["runtime"]
    if runtime not in ("static","python-fastapi"):
        raise ValueError("Managed runtime supports static and python-fastapi; node-web remains operator-only")
    req=[]
    if runtime=="python-fastapi":
        if not (source/"backend/main.py").is_file() or not (source/"backend/tests").is_dir() or not (source/"requirements.txt").is_file():
            raise ValueError("FastAPI recipe needs backend/main.py, backend/tests and root requirements.txt")
        for line in (source/"requirements.txt").read_text(encoding="utf-8").splitlines():
            line=line.strip()
            if not line or line.startswith("#"):continue
            if not REQUIREMENT.fullmatch(line) or re.split(r"\[|==",line)[0].lower().replace("_","-") not in ALLOWED_PY:
                raise ValueError("Requirements must be approved package names, optionally exact versions; direct URLs/options are forbidden")
            req.append(line)
        if not req or len(req)>50:raise ValueError("Invalid bounded requirements list")
    f=source/"frontend/package.json"
    if f.is_file():
        pkg=json.loads(f.read_text(encoding="utf-8"))
        if not isinstance(pkg,dict) or not isinstance(pkg.get("scripts",{}).get("build"),str) or pkg.get("workspaces"):
            raise ValueError("Managed frontend recipe requires a single Vite build package")
        for group in ("dependencies","devDependencies","optionalDependencies","peerDependencies"):
            for name,version in (pkg.get(group) or {}).items():
                if not re.fullmatch(r"(?:@[a-z0-9_.-]+/)?[a-z0-9_.-]+",str(name)) or not isinstance(version,str) or not re.fullmatch(r"[~^<>=*0-9.xX |.-]{1,80}",version):
                    raise ValueError("Frontend dependencies must be registry semver ranges; no URLs, local files or Git references")
    return {"runtime":runtime,"healthPath":plan["healthPath"],"requirements":req}

def copy_snapshot(store,owner,pid,snapshot,dest):
    source=store.snapshot_base_dir(owner,pid,snapshot["revision"])
    dest.mkdir()
    total=0
    for row in snapshot["files"]:
        name=clean_relative_path(row["name"])
        if name!=row["name"]:raise ValueError("Snapshot path changed")
        src=source/name; target=dest/name; target.parent.mkdir(parents=True,exist_ok=True)
        # On Linux O_NOFOLLOW denies final symlinks; check every path component and inode.
        if any(p.is_symlink() for p in [src,*src.parents] if p!=source.parent and p.is_relative_to(source)):
            raise ValueError("Snapshot contains a link")
        fd=os.open(src,os.O_RDONLY|getattr(os,"O_NOFOLLOW",0))
        with os.fdopen(fd,"rb") as inp, target.open("xb") as out:
            st=os.fstat(inp.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_size!=row["size"]:raise ValueError("Snapshot changed")
            h=hashlib.sha256();n=0
            while chunk:=inp.read(131072):
                n+=len(chunk);total+=len(chunk)
                if n>row["size"] or total>MAX_BYTES:raise ValueError("Snapshot size changed")
                h.update(chunk);out.write(chunk)
            if n!=row["size"] or h.hexdigest()!=row["sha256"]:raise ValueError("Snapshot hash changed")
    return dest

def sandbox_argv(provision,source,config,mode):
    # Linux only. No writable host mounts, host environment, host filesystem, shared network,
    # ssh keys, server tokens or docker sockets. Bound writable tmpfs and namespace lifetime.
    a=[shutil.which("bwrap") or "/usr/bin/bwrap","--unshare-all","--cap-add","CAP_NET_ADMIN","--cap-add","CAP_SETPCAP",
       "--die-with-parent","--new-session","--ro-bind","/usr","/usr","--symlink","usr/bin","/bin",
       "--symlink","usr/lib","/lib","--symlink","usr/lib64","/lib64","--proc","/proc","--dev","/dev",
       "--size",str(768*1024*1024),"--tmpfs","/work","--size",str(64*1024*1024),"--tmpfs","/tmp",
       "--dir","/run","--ro-bind",str(BOOTSTRAP),"/run/cove-worker.py","--ro-bind",str(config),"/run/cove-deploy-config.json",
       "--ro-bind",str(provision["TOOL_ROOT"]),"/tools","--clearenv","--setenv","PATH","/tools/bin:/usr/bin:/bin",
       "--setenv","HOME","/work","--setenv","LC_ALL","C","--chdir","/work"]
    if mode=="build":
        a+=["--ro-bind",str(source),"/input","--ro-bind",str(provision["WHEELHOUSE"]),"/deps/wheels",
            "--ro-bind",str(provision["NPM_CACHE"]),"/deps/npm"]
    else:a+=["--ro-bind",str(source),"/release"]
    scope="cove-managed-"+secrets.token_hex(12)
    memory="1100M" if mode=="build" else "512M"
    # The whole sandbox process tree, including model-authored subprocesses, is bounded.
    return [shutil.which("systemd-run") or "/usr/bin/systemd-run","--user","--scope","--quiet","--collect",
            "--unit="+scope,"--property=MemoryMax="+memory,"--property=TasksMax=64","--property=CPUQuota=150%",
            "--property=RuntimeMaxSec="+("500" if mode=="build" else "28800"),"--"]+a+["/usr/bin/python3","-B","/run/cove-worker.py",mode]

def scope_env():
    uid=os.geteuid()
    return {**SAFE_ENV,"XDG_RUNTIME_DIR":f"/run/user/{uid}","DBUS_SESSION_BUS_ADDRESS":f"unix:path=/run/user/{uid}/bus"}

def _kill(proc):
    if proc:
        for arg in proc.args:
            if isinstance(arg,str) and re.fullmatch(r"--unit=cove-managed-[0-9a-f]{24}",arg):
                try:subprocess.run(["/usr/bin/systemctl","--user","stop",arg.split("=",1)[1]+".scope"],env=scope_env(),stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=6)
                except (OSError,subprocess.TimeoutExpired):pass
                break
    if proc and proc.poll() is None:
        proc.terminate()
        try:proc.wait(timeout=3)
        except subprocess.TimeoutExpired:proc.kill();proc.wait()

def run_build(argv,archive,valid):
    if not valid():raise ValueError("Approval changed before build")
    proc=subprocess.Popen(argv,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=scope_env())
    out=0; logs=bytearray(); deadline=time.monotonic()+BUILD_SECONDS
    try:
        with archive.open("xb") as f:
            pipes={proc.stdout:"out",proc.stderr:"err"}
            while pipes:
                if time.monotonic()>deadline or not valid():raise ValueError("Build cancelled, approval stale, or deadline exceeded")
                for pipe in select.select(list(pipes),[],[],.25)[0]:
                    data=os.read(pipe.fileno(),65536)
                    if not data:
                        pipes.pop(pipe);continue
                    if pipes[pipe]=="out":
                        out+=len(data)
                        if out>MAX_RELEASE:raise ValueError("Built artifact exceeds size limit")
                        f.write(data)
                    else:
                        logs.extend(data);del logs[:-8000]
        if proc.wait(timeout=5)!=0:raise ValueError("Isolated build/test failed: "+logs.decode("utf-8","replace")[-1800:])
        if not out:raise ValueError("Build produced no artifact")
        return logs.decode("utf-8","replace")[-8000:]
    finally:_kill(proc)

def unpack_release(archive,dest,snapshot):
    dest.mkdir();count=0;total=0;seen=set()
    with zipfile.ZipFile(archive) as z:
        rows=z.infolist()
        if not rows or len(rows)>MAX_ARTIFACT_FILES:raise ValueError("Artifact inventory too large")
        for row in rows:
            name=row.filename
            if name in seen or name.startswith("/") or "\\" in name or len(name)>512 or any(p in ("",".","..") for p in name.split("/")) or name.split("/")[0] not in ("source","deps","static"):
                raise ValueError("Invalid artifact path")
            if row.is_dir() or stat.S_ISLNK(row.external_attr>>16):raise ValueError("Artifact must contain regular files")
            seen.add(name); count+=1;total+=row.file_size
            if total>MAX_RELEASE or row.file_size>MAX_FILE_BYTES:raise ValueError("Artifact exceeds limits")
            target=dest/name;target.parent.mkdir(parents=True,exist_ok=True)
            with z.open(row) as inp,target.open("xb") as out:
                n=0
                while data:=inp.read(131072):
                    n+=len(data)
                    if n>row.file_size:raise ValueError("Artifact changed")
                    out.write(data)
                if n!=row.file_size:raise ValueError("Artifact truncated")
    expected={"source/"+r["name"]:r for r in snapshot["files"]}
    if set(n for n in seen if n.startswith("source/"))!=set(expected):raise ValueError("Release source differs from approved checkpoint")
    for name,row in expected.items():
        p=dest/name
        if p.stat().st_size!=row["size"] or hashlib.sha256(p.read_bytes()).hexdigest()!=row["sha256"]:
            raise ValueError("Release source hash differs from approved checkpoint")
    return hashlib.sha256(archive.read_bytes()).hexdigest()

class Runtime:
    def __init__(self,argv):
        self.proc=subprocess.Popen(argv,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=scope_env())
        self.lock=threading.Lock();self.buf=bytearray()
    def alive(self):return self.proc.poll() is None
    def close(self):_kill(self.proc)
    def read(self,seconds):
        deadline=time.monotonic()+seconds
        while time.monotonic()<deadline:
            if b"\n" in self.buf:
                line,rest=self.buf.split(b"\n",1);self.buf=bytearray(rest)
                if len(line)>MAX_LINE:raise ValueError("Runtime response too large")
                return json.loads(line)
            if len(self.buf)>MAX_LINE:raise ValueError("Runtime response too large")
            if select.select([self.proc.stdout],[],[],.20)[0]:
                data=os.read(self.proc.stdout.fileno(),32768)
                if not data:break
                self.buf.extend(data)
        raise ValueError("Runtime response missing or timed out")
    def ready(self):
        v=self.read(35)
        if v.get("ready") is not True or not 200<=int(v.get("health",0))<300:raise ValueError("Runtime health check failed")
        return int(v["health"])
    def get(self,path):
        if not self.lock.acquire(timeout=2):raise ValueError("Managed app is busy")
        try:
            rid=secrets.token_hex(8)
            self.proc.stdin.write((json.dumps({"action":"get","id":rid,"path":path})+"\n").encode());self.proc.stdin.flush()
            v=self.read(10)
            if v.get("id")!=rid:raise ValueError("Runtime response mismatch")
            raw=base64.b64decode(v.get("body",""),validate=True)
            status=int(v.get("status",0))
            if len(raw)>1024*1024 or v.get("type")!="application/json" or not (200<=status<300 or 400<=status<600):
                raise ValueError("App did not return a bounded JSON response")
            json.loads(raw)
            return raw,status
        except Exception:
            self.close();raise
        finally:self.lock.release()

class ManagedDeployer:
    """One build at a time, two live apps maximum. No durable false-running status."""
    def __init__(self,store):
        self.store=store;self.entries={};self.tickets={};self.lock=threading.RLock()
    def valid(self,e):
        p=self.store.get_project(e["owner"],e["projectId"]) or {};r=p.get("deploymentReview") or {}
        return (not p.get("busy") and r.get("status")=="approved-awaiting-deployer" and r.get("requestId")==e["requestId"] and r.get("digest")==e["digest"]
                and (not e.get("hostDiagnostics") or (p.get("hostDiagnosticsEnabled") and diagnostics_permitted())))
    def _public(self,e):
        if not e:return {"status":"idle","available":available()}
        return {k:e[k] for k in ("status","projectId","requestId","digest","revision","message","artifactSha256","health") if k in e}|{"available":available()}
    def status(self,owner,pid):
        e=self.entries.get((owner,pid))
        if e and (not self.valid(e) or (e.get("runtime") and not e["runtime"].alive()) or time.monotonic()>e["expires"]):
            self.stop(owner,pid)
        return self._public(self.entries.get((owner,pid)))
    def stop(self,owner,pid):
        e=self.entries.get((owner,pid))
        if e:
            e["stopped"]=True
            if runtime:=e.get("runtime"):runtime.close()
            if e["status"] not in ("failed","cancelled"):e["status"]="stopped";e["message"]="Managed app stopped or approval changed."
        for k,v in list(self.tickets.items()):
            if (v["owner"],v["projectId"])==(owner,pid):self.tickets.pop(k,None)
    async def start(self,admin,pid,digest,request_id,lookup):
        provision=deployed_config()
        if any(provision[k].is_relative_to(self.store.root.resolve()) for k in ("TOOL_ROOT","WHEELHOUSE","NPM_CACHE")):
            raise ValueError("Managed cache locations cannot be inside workspace or Cove data storage")
        snap=await asyncio.to_thread(verified_handoff,self.store,admin,pid,digest,request_id)
        if snap["plan"]["hostDiagnostics"] and not (diagnostics_permitted() and (self.store.get_project(admin.id,pid) or {}).get("hostDiagnosticsEnabled")):
            raise ValueError("Explicit active host-diagnostics consent is required for app metrics")
        key=(admin.id,pid)
        with self.lock:
            if any(e["status"] in ("building","validating") for e in self.entries.values()):
                raise ValueError("Another managed build is active")
            if sum(e["status"]=="published" for k,e in self.entries.items() if k!=key)>=2:
                raise ValueError("Stop another managed app first")
            existing=self.entries.get(key)
            if existing and existing["status"]=="published" and existing["requestId"]==request_id and self.valid(existing):
                return self._public(existing)
            if key in self.entries:self.stop(*key)
            e={**{k:snap[k] for k in ("projectId","digest","revision")},"owner":admin.id,"requestId":request_id,
               "status":"building","message":"Preparing verified build","stopped":False,"expires":time.monotonic()+APP_TTL,
               "hostDiagnostics":snap["plan"]["hostDiagnostics"],"diagnostics_lock":asyncio.Lock()}
            self.entries[key]=e
        e["task"]=asyncio.create_task(self._run(e,snap,provision,lookup))
        return self._public(e)
    async def _run(self,e,snap,provision,lookup):
        # A private staging tree exists only for this attempt. Never bind the real workspace into app code.
        owner,pid=e["owner"],e["projectId"]
        try:
            work=Path(tempfile.mkdtemp(prefix="cove-managed-",dir=self.store.root))
        except OSError:
            e.update(status="failed",message="Unable to allocate private managed staging directory.")
            return
        e["work"]=work
        def valid():return not e["stopped"] and self.valid(e)
        def build():
            src=copy_snapshot(self.store,owner,pid,snap,work/"snapshot")
            cfg=validate_recipe(src,snap["plan"])
            config=work/"trusted.json";config.write_text(json.dumps(cfg),encoding="utf-8")
            archive=work/"built.zip";run_build(sandbox_argv(provision,src,config,"build"),archive,valid)
            dest=work/"release";sha=unpack_release(archive,dest,snap)
            if (src/"frontend/package.json").is_file() and not (dest/"static/index.html").is_file():
                raise ValueError("Built frontend index unavailable")
            # Artifact is host-owned and ready; discard redundant archive/snapshot to save space.
            archive.unlink();shutil.rmtree(src)
            return cfg,config,dest,sha
        try:
            cfg,config,dest,sha=await asyncio.to_thread(build)
            if not valid():raise ValueError("Approval changed during build")
            e["status"]="validating";e["message"]="Isolated build completed; checking runtime."
            if cfg["runtime"]=="python-fastapi":
                runtime=Runtime(sandbox_argv(provision,dest,config,"runtime"));e["runtime"]=runtime
                health=await asyncio.to_thread(runtime.ready)
            else:
                hp=cfg["healthPath"].strip("/") or "index.html"
                if not (dest/"static"/hp).is_file():raise ValueError("Static health asset missing")
                health=200
            fresh=await lookup(owner)
            await asyncio.to_thread(verified_handoff,self.store,fresh,pid,e["digest"],e["requestId"])
            if not valid():raise ValueError("Approval changed before publication")
            e.update(status="published",message="Managed app built, tested and health-checked; private access only.",artifactSha256=sha,health=health,release=dest,origin=provision["origin"])
            while valid() and time.monotonic()<e["expires"] and (not e.get("runtime") or e["runtime"].alive()):
                await asyncio.sleep(3)
                fresh=await lookup(owner)
                if getattr(fresh,"role",None)!="admin":break
            with self.lock:
                if self.entries.get((owner,pid)) is e:self.stop(owner,pid)
        except Exception as exc:
            if not e["stopped"]:
                e.update(status="failed",message=str(exc)[:2000])
                with self.lock:
                    if self.entries.get((owner,pid)) is e:self.stop(owner,pid)
        finally:
            if e.get("runtime"):e["runtime"].close()
            # Avoid retaining executable artifacts or private project content when stopped.
            shutil.rmtree(work,ignore_errors=True)
    def ticket(self,owner,pid):
        e=self.entries.get((owner,pid))
        if not e or self.status(owner,pid)["status"]!="published":raise ValueError("No healthy managed app is published")
        for k,v in list(self.tickets.items()):
            if v["exp"]<time.monotonic():self.tickets.pop(k,None)
        if len(self.tickets)>=64:raise ValueError("Too many active managed app sessions")
        raw=secrets.token_urlsafe(32);self.tickets[hashlib.sha256(raw.encode()).hexdigest()]={"owner":owner,"projectId":pid,"requestId":e["requestId"],"exp":time.monotonic()+TICKET_TTL}
        return raw
    def resolve(self,token):
        info=self.tickets.get(hashlib.sha256(token.encode()).hexdigest())
        if not info or time.monotonic()>=info["exp"]:raise PermissionError("Managed session expired")
        owner,pid=info["owner"],info["projectId"];e=self.entries.get((owner,pid))
        if not e or self.status(owner,pid)["status"]!="published" or e["requestId"]!=info["requestId"]:
            raise PermissionError("Managed app unavailable")
        return e
    def asset(self,e,path):
        path=clean_relative_path(path or "index.html")
        allowed={".html": "text/html",".js":"text/javascript",".mjs":"text/javascript",".css":"text/css",".json":"application/json",".svg":"image/svg+xml",".png":"image/png",".jpg":"image/jpeg",".jpeg":"image/jpeg",".webp":"image/webp",".gif":"image/gif",".ico":"image/x-icon",".woff":"font/woff",".woff2":"font/woff2",".ttf":"font/ttf"}
        p=e["release"]/"static"/path
        if p.suffix.lower() not in allowed or p.is_symlink() or not p.is_file() or p.stat().st_size>MAX_FILE_BYTES:raise FileNotFoundError("Managed asset not found")
        return p.read_bytes(),allowed[p.suffix.lower()]
