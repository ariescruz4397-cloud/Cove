"""Trusted entrypoint INSIDE the managed bubblewrap sandbox; never on the host."""
from __future__ import annotations
import base64
import ctypes
import json
import os
import pathlib
import re
import resource
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

P = pathlib.Path
WORK = P("/work")
INPUT = P("/input")
RELEASE = P("/release")
MAX_BODY = 1024 * 1024
MAX_FILES = 20000
MAX_RELEASE = 150 * 1024 * 1024

def lock_down():
    """Bring up only private loopback, then drop every capability before project code."""
    import fcntl
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        data = fcntl.ioctl(sock.fileno(), 0x8913, struct.pack("16sH", b"lo", 0))
        flags = struct.unpack("16sH", data)[1] | 1
        fcntl.ioctl(sock.fileno(), 0x8914, struct.pack("16sH", b"lo", flags))
    libc = ctypes.CDLL(None, use_errno=True)
    class Header(ctypes.Structure):
        _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]
    class Data(ctypes.Structure):
        _fields_ = [("effective", ctypes.c_uint32), ("permitted", ctypes.c_uint32), ("inheritable", ctypes.c_uint32)]
    for cap in range(64):
        libc.prctl(24, cap, 0, 0, 0)  # PR_CAPBSET_DROP
    if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.capset(ctypes.byref(Header(0x20080522, 0)), ctypes.byref((Data * 2)())) != 0:
        raise RuntimeError("Could not remove sandbox capabilities")
    status = P("/proc/self/status").read_text()
    if not re.search(r"(?m)^CapEff:\s+0+$", status) or not re.search(r"(?m)^NoNewPrivs:\s+1$", status):
        raise RuntimeError("Sandbox capability verification failed")
    if any(n != "lo" for _, n in socket.if_nameindex()):
        raise RuntimeError("Sandbox unexpectedly has an external interface")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_RELEASE, MAX_RELEASE))
    resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (360, 360))
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
    resource.setrlimit(resource.RLIMIT_NPROC, (128, 128))

def run(argv, cwd, stage, env=None):
    log = WORK / "build.log"
    print("stage: " + stage, file=sys.stderr, flush=True)
    with log.open("wb") as f:
        p = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, timeout=240)
    if p.returncode:
        with log.open("rb") as f:
            f.seek(max(0, log.stat().st_size - 3000))
            detail = f.read(3000).decode("utf-8", "replace")
        raise RuntimeError(stage + " failed (exit " + str(p.returncode) + "):\n" + detail)

def collect_zip(z, base, prefix, count):
    for f in sorted(base.rglob("*")):
        if f.is_symlink() or (not f.is_dir() and not f.is_file()):
            raise RuntimeError("Artifact contains a link or special file")
        if f.is_dir():
            continue
        rel = f.relative_to(base).as_posix()
        if f.stat().st_nlink != 1:
            raise RuntimeError("Artifact contains hard link")
        count[0] += 1
        count[1] += f.stat().st_size
        if count[0] > MAX_FILES or count[1] > MAX_RELEASE:
            raise RuntimeError("Artifact exceeds bounded release size")
        z.write(f, prefix + "/" + rel)

def build(config):
    src = WORK / "src"
    shutil.copytree(INPUT, src)
    deps = WORK / "deps"; deps.mkdir()
    static = WORK / "static"; static.mkdir()
    runtime = config["runtime"]
    env = dict(os.environ, HOME="/work/home", TMPDIR="/tmp", PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH="/work/deps:/work/src", PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
               NPM_CONFIG_OFFLINE="true", NPM_CONFIG_IGNORE_SCRIPTS="true", NPM_CONFIG_AUDIT="false",
               NPM_CONFIG_FUND="false", DATABASE_URL="sqlite:////work/test.db")
    P(env["HOME"]).mkdir()
    if runtime == "python-fastapi":
        req = config["requirements"]
        # Every argv item was checked again by trusted launcher. No project flags, URLs, or shell.
        run(["/tools/bin/python", "-m", "pip", "install", "--no-index", "--find-links=/deps/wheels",
             "--only-binary=:all:", "--disable-pip-version-check", "--target", "/work/deps", "pytest", *req],
            src, "install Python packages from approved wheelhouse", env)
        run(["/tools/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "backend/tests"],
            src, "backend tests", env)
    frontend = src / "frontend"
    if (frontend / "package.json").is_file():
        # npm scripts may execute project code ONLY inside the isolated build sandbox.
        cache = WORK / "npm-cache"
        shutil.copytree("/deps/npm", cache)
        cmd = "ci" if (frontend / "package-lock.json").is_file() else "install"
        run(["/usr/bin/npm", cmd, "--offline", "--ignore-scripts", "--no-audit", "--no-fund", "--cache", str(cache)],
            frontend, "install frontend packages from approved offline cache", env)
        run(["/usr/bin/npm", "run", "build", "--", "--base=./"],
            frontend, "frontend build", env)
        dist = frontend / "dist"
        if dist.is_symlink() or not (dist / "index.html").is_file():
            raise RuntimeError("Frontend build did not produce dist/index.html")
        shutil.copytree(dist, static, dirs_exist_ok=True, symlinks=True)
    elif runtime == "static":
        # Plain static projects only: never publish arbitrary source or hidden files.
        for f in INPUT.rglob("*"):
            if f.is_file() and f.suffix.lower() in {".html",".css",".js",".mjs",".json",".svg",".png",".jpg",".jpeg",".webp",".gif",".ico",".woff",".woff2",".ttf"} and not f.name.startswith(".") and f.name != "cove-deploy.json":
                dest = static / f.relative_to(INPUT);dest.parent.mkdir(parents=True, exist_ok=True);shutil.copyfile(f,dest)
        if not (static / "index.html").is_file():
            raise RuntimeError("Static project needs index.html at root")
    count = [0, 0]
    with zipfile.ZipFile(sys.stdout.buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as z:
        collect_zip(z, INPUT, "source", count)
        collect_zip(z, deps, "deps", count)
        collect_zip(z, static, "static", count)

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): return None

def runtime(config):
    # Project starts inside a new private network/PID namespace, not on the host.
    log = WORK / "runtime.log"
    flags = dict(os.environ, HOME="/work", TMPDIR="/tmp", PYTHONPATH="/release/deps:/release/source",
                 PYTHONDONTWRITEBYTECODE="1", DATABASE_URL="sqlite:////work/app.db")
    proc = None
    try:
        with log.open("wb") as out:
            proc = subprocess.Popen(["/tools/bin/python","-m","uvicorn","backend.main:app","--host","127.0.0.1","--port","8765","--no-access-log"],
                                    cwd=WORK,env=flags,stdin=subprocess.DEVNULL,stdout=out,stderr=out)
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        def get(path):
            if not isinstance(path,str) or not re.fullmatch(r"/[A-Za-z0-9_./?&=%+-]{0,512}",path) or "//" in path or ".." in path:
                return {"status":400,"type":"application/json","body":""}
            try:
                response=opener.open("http://127.0.0.1:8765"+path,timeout=5)
            except urllib.error.HTTPError as e: response=e
            with response:
                raw=response.read(MAX_BODY+1)
                if len(raw)>MAX_BODY: raise RuntimeError("App response too large")
                # Only JSON data; never reflect untrusted headers/cookies/redirects.
                return {"status":response.status,"type":response.headers.get_content_type(),"body":base64.b64encode(raw).decode()}
        deadline=time.monotonic()+25
        health=None
        while time.monotonic()<deadline and proc.poll() is None:
            try:
                health=get(config["healthPath"])
                if 200<=health["status"]<300:break
            except (OSError,urllib.error.URLError):pass
            time.sleep(.25)
        if not health or not 200<=health["status"]<300 or proc.poll() is not None:
            raise RuntimeError("Managed runtime failed its local HTTP health check")
        print(json.dumps({"ready":True,"health":health["status"]}),flush=True)
        for raw in sys.stdin.buffer:
            if len(raw)>1024: break
            msg=json.loads(raw)
            if msg.get("action")=="stop":break
            if msg.get("action")!="get" or not isinstance(msg.get("id"),str):break
            try: reply=get(msg.get("path"))
            except Exception:reply={"status":502,"type":"application/json","body":""}
            print(json.dumps({"id":msg["id"],**reply}),flush=True)
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:proc.wait(timeout=3)
            except subprocess.TimeoutExpired:proc.kill();proc.wait()

if __name__=="__main__":
    try:
        lock_down()
        cfg=json.loads(P("/run/cove-deploy-config.json").read_text())
        if sys.argv[1]=="build":build(cfg)
        elif sys.argv[1]=="runtime":runtime(cfg)
        else:raise RuntimeError("Invalid trusted worker mode")
    except Exception as exc:
        print("managed worker: "+str(exc)[:3500],file=sys.stderr,flush=True)
        raise SystemExit(1)
