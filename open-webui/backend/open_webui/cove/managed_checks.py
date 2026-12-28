"""Test-only lane of the managed builder. No runtime, capability or deploy approval."""
import asyncio
import json
import os
import re
import secrets
import shutil
import time

from . import managed_deployment as md
from .deploy_requests import reviewed_snapshot

# Audited direct dependency versions in the MacNAS operator cache.
PINS = {"react":"18.3.1", "react-dom":"18.3.1", "axios":"1.23.0", "recharts":"2.15.4",
        "@vitejs/plugin-react":"4.7.0", "typescript":"5.9.3", "vite":"6.4.6"}
STAGES = {"install Python packages from approved wheelhouse":"Python install",
          "backend tests":"pytest", "install frontend packages from approved offline cache":"npm offline",
          "frontend build":"Vite build"}
TTL = 300


def receipt(logs):
    # Only bounded numeric diagnostics. No filenames, assertion text, logs or credentials.
    result = []
    for line in logs.decode("ascii", "replace").splitlines():
        m = re.fullmatch(r"result: (.{1,64}) (exit -?[0-9]{1,4}|timeout)",line)
        if m and m[1] in STAGES:
            result.append(STAGES[m[1]]+" · "+m[2])
        elif re.fullmatch(r"pytest: [0-9]{1,6} (passed|failed|skipped|errors?|xfailed|xpassed)",line):
            result.append(line)
    return result[:10]


def require_evidence(cfg, results):
    """Fail closed if the selected recipe didn't produce the reviewed checks."""
    expected = []
    if cfg["runtime"] == "python-fastapi":
        expected += ["Python install", "pytest"]
        if not any(re.fullmatch(r"pytest: [1-9][0-9]{0,5} passed", line) for line in results):
            raise md.BuildFailed("No passing pytest cases confirmed. Check skipped tests and restore the pytest summary.")
    if cfg["testVite"]:
        expected += ["npm offline", "Vite build"]
    actual = [line for line in results if not line.startswith("pytest:")]
    if actual != [stage+" · exit 0" for stage in expected]:
        raise md.BuildFailed("Incomplete test/build evidence. Keep project tests from changing the reviewed build steps.")


def plan_for(snap):
    files = {r["name"] for r in snap["files"]}
    py = any(n.startswith("backend/") or n=="requirements.txt" or n.endswith(".py") for n in files)
    vite = any(n.startswith("frontend/") for n in files)
    plan = dict(runtime="python-fastapi" if py else "static", healthPath="/health" if py else "/")
    steps = []
    if py:
        steps.append("Install offline wheels and run pytest -q backend/tests.")
    if vite:
        steps.append("Install offline npm packages (scripts disabled) and build Vite with relative assets.")
    if not steps:
        steps.append("Verify the static index.html and archive only. No browser or script tests.")
    return plan, steps, vite


def preflight(src, snap, provision):
    plan, _, vite = plan_for(snap)
    if (src/"package.json").exists():
        raise ValueError("Move the Vite project to frontend/ with package.json and index.html. Node servers are unsupported.")
    if vite and not all((src/"frontend"/f).is_file() for f in ("package.json","index.html")):
        raise ValueError("Save frontend/package.json and frontend/index.html for a Vite build, or use a root static index.html without a frontend/ tree.")
    if plan["runtime"] == "python-fastapi":
        if not all((src/f).is_file() for f in ("backend/main.py","requirements.txt")):
            raise ValueError("Save backend/main.py exporting app, root requirements.txt and backend/tests/test_app.py with real assertions.")
        if not any(re.fullmatch(r"backend/tests/(?:[^/]+/)*(?:test_[^/]*|[^/]+_test)\.py",r["name"]) for r in snap["files"]):
            raise ValueError("Add pytest tests under backend/tests/test_app.py and save a checkpoint.")
    if not vite and plan["runtime"]=="static" and not any(r["name"]=="index.html" and r["size"] for r in snap["files"]):
        raise ValueError("Save a nonempty root index.html or a supported FastAPI or Vite project.")
    cfg=md.validate_recipe(src,plan)
    wheels={tuple(f.name.lower().split("-")[:2]) for f in provision["WHEELHOUSE"].glob("*.whl")}
    for req in (cfg["requirements"]+["pytest","httpx"] if cfg["requirements"] else []):
        name, _, version=req.lower().partition("==")
        if "[" in name and name!="uvicorn[standard]":
            raise ValueError("Only uvicorn[standard] extras are supported. Remove other extras and save again.")
        key=name.split("[")[0].replace("-","_")
        choices=sorted(v for k,v in wheels if k==key)
        if not choices:
            raise ValueError("A required wheel is absent. Use available packages such as fastapi, uvicorn, httpx, sqlmodel, psutil and pydantic.")
        if version and version not in choices:
            raise ValueError("Update "+key+" to the cached version "+choices[0]+" or omit its version and save again.")
    if vite:
        pkg=md._metadata(src/"frontend/package.json",65536)
        deps={**pkg.get("dependencies",{}), **pkg.get("devDependencies",{})}
        if (pkg.get("optionalDependencies") or pkg.get("peerDependencies") or
                set(pkg.get("dependencies",{})) & set(pkg.get("devDependencies",{})) or
                any(PINS.get(k)!=v for k,v in deps.items())):
            raise ValueError("Pin only the packages needed, without ^ or ~. Use dependencies or devDependencies once per package: "+
                             ", ".join(k+" "+v for k,v in PINS.items())+". Save a new checkpoint.")
        lock=src/"frontend/package-lock.json"
        if lock.exists():
            packages=md._metadata(lock,2*1024*1024)["packages"]
            if any(packages.get("node_modules/"+k,{}).get("version")!=v for k,v in deps.items()):
                raise ValueError("Replace the stale frontend lock with a matching trusted npm v3 lock or omit it for offline installation.")
    return cfg


class ProjectChecks:
    """Process-local single-use reviews. A restart invalidates every pending grant."""
    def __init__(self,manager):
        self.manager=manager
        self.store=manager.store
        self.records={}
        self.review_lock=asyncio.Lock()

    def running(self):
        return any(r.get("task") and not r["task"].done() for r in self.records.values())

    def valid(self,r):
        owner,pid=r["owner"],r["projectId"]
        p=self.store.get_project(owner,pid)
        return (not r.get("cancel") and p and p.get("mode")=="code" and not p.get("busy")
                and self.store.latest_checkpoint_rev(owner,pid)==r["revision"])

    def status(self,owner,pid):
        r=self.records.get((owner,pid))
        if not r:
            return {"status":"idle"}
        if r["status"]=="pending-review" and time.monotonic()>=r["expires"]:
            r.update(status="expired",message="Review this checkpoint again before running.")
        return {k:r[k] for k in ("mode","status","projectId","revision","fileCount","bytes","requestId",
                                 "digest","runtime","steps","message","results")}

    def snapshot(self,owner,pid):
        return reviewed_snapshot(self.store,owner,pid,test_only=True)

    def provision(self):
        provision=md.deployed_config()
        root=self.store.root.resolve()
        for name in ("TOOL_ROOT","NPM_CACHE","WHEELHOUSE"):
            cache=provision[name].resolve()
            if cache.is_relative_to(root) or root.is_relative_to(cache):
                raise ValueError("Ask the operator to separate the managed cache from Cove data.")
        return provision

    def inspect(self,owner,pid):
        snap=self.snapshot(owner,pid)
        plan,steps,vite=plan_for(snap)
        result={k:snap[k] for k in ("projectId","mode","revision","digest","fileCount","bytes")}
        result.update(runtime=plan["runtime"]+(" + Vite" if vite else ""), steps=steps,
                      status="pending-review",message="Ready for one isolated run.")
        provision=self.provision()
        work,lease=md._staging(self.store.root)
        try:
            src=md.copy_snapshot(self.store,owner,pid,snap,work/"snapshot")
            try:
                preflight(src,snap,provision)
            except (UnicodeError,TypeError,KeyError,RecursionError,AttributeError):
                result.update(status="blocked",message="Use valid UTF-8 requirements and a valid frontend package and lockfile.")
            except ValueError as exc:
                result.update(status="blocked",message=str(exc)[:550])
        finally:
            try:shutil.rmtree(work)
            finally:os.close(lease)
        return result

    async def review(self,owner,pid):
        key=(owner,pid)
        if self.review_lock.locked():
            raise ValueError("Another checkpoint review is in progress. Try again shortly.")
        async with self.review_lock:
            now=time.monotonic()
            for k,r in list(self.records.items()):
                if now-r["expires"]>3600 and r["status"]!="building":
                    self.records.pop(k,None)
            if key not in self.records and len(self.records)>=256:
                raise ValueError("Recent test history is full. Wait for older records to expire.")
            old=self.records.get(key)
            if old and old["status"]=="building":
                return self.status(*key)
            result=await asyncio.to_thread(self.inspect,owner,pid)
            if old and old["status"]=="building":
                return self.status(*key)
            if not old or old["digest"]!=result["digest"] or old["status"]!="pending-review" or time.monotonic()>=old["expires"] or result["status"]=="blocked":
                result.update(requestId=secrets.token_hex(16),owner=owner,expires=time.monotonic()+TTL,results=[])
                self.records[key]=result
            return self.status(*key)

    async def approve(self,owner,pid,decision,lookup):
        # Reject stale bytes before queuing. Recheck after the await, then in the worker.
        r=self.status(owner,pid)
        if r["status"]!="pending-review" or any(r[k]!=getattr(decision,k) for k in ("digest","requestId","mode")):
            raise ValueError("Review expired, changed or used. Review the latest checkpoint.")
        try:
            snap=await asyncio.to_thread(self.snapshot,owner,pid)
            if snap["digest"]!=decision.digest:
                raise ValueError()
        except (ValueError,OSError,RecursionError,TypeError):
            raise ValueError("Saved files changed. Save and review the latest checkpoint.") from None
        return self.decide(owner,pid,decision,True,lookup)

    def decide(self,owner,pid,decision,approve,lookup):
        key=(owner,pid)
        with self.manager.lock:
            self.status(*key)
            r=self.records.get(key)
            if (not r or decision.mode!=r["mode"] or decision.requestId!=r["requestId"] or decision.digest!=r["digest"]
                    or r["status"] not in ("pending-review","building")):
                raise ValueError("Review expired, changed or used. Review the latest checkpoint.")
            if not approve:
                r["cancel"]=True
                if r["status"]=="pending-review":
                    r.update(status="cancelled",message="Review cancelled. Nothing ran.")
                else:
                    r["message"]="Stopping the isolated job and clearing temporary files."
                return self.status(*key)
            if r["status"]!="pending-review":
                raise ValueError("This approval was already used.")
            if self.running() or any(e["status"] in ("building","validating") or
                    (e.get("stopped") and e.get("task") and not e["task"].done())
                    for e in self.manager.entries.values()):
                raise ValueError("Another managed build is active. Wait for it to finish and review again.")
            if not self.valid(r):
                r.update(status="stale",message="Saved files changed. Review again.")
                raise ValueError(r["message"])
            r.update(status="building",message="Verifying checkpoint and running only the reviewed steps.")
            r["task"]=asyncio.create_task(self.run(r,lookup))
            return self.status(*key)

    async def run(self,r,lookup):
        owner,pid=r["owner"],r["projectId"]
        def valid():
            return self.valid(r)
        def verify():
            snap=self.snapshot(owner,pid)
            if snap["digest"]!=r["digest"] or not valid():
                raise md.BuildFailed("Checkpoint changed. Save and review again.")
            return snap
        def build():
            snap=verify()
            provision=self.provision()
            work,lease=md._staging(self.store.root)
            try:
                src=md.copy_snapshot(self.store,owner,pid,snap,work/"snapshot")
                cfg=preflight(src,snap,provision)
                cfg["testVite"]=(src/"frontend/package.json").is_file()
                config=work/"trusted.json"
                config.write_text(json.dumps(cfg),encoding="utf-8")
                archive=work/"test.zip"
                md.run_build(md.sandbox_argv(provision,src,config,"build"),archive,valid,
                             lambda logs:r.update(results=receipt(logs)))
                if not valid():raise md.BuildFailed("Checkpoint changed.")
                require_evidence(cfg,r["results"])
                dest=work/"validated"
                md.unpack_release(archive,dest,snap)
                if (src/"frontend/package.json").exists() or cfg["runtime"]=="static":
                    index=dest/"static/index.html"
                    if not index.is_file() or not index.stat().st_size:
                        raise md.BuildFailed("Build did not produce a nonempty index.html. Check frontend/dist.")
                verify()
            finally:
                try:shutil.rmtree(work)
                finally:os.close(lease)

        status,message="failed","Could not verify the checkpoint or isolated build. Save again and check worker provisioning."
        try:
            if not self.manager.is_admin(await lookup(owner),owner):
                raise PermissionError()
            job=asyncio.create_task(asyncio.to_thread(build))
            try:
                while not job.done():
                    done,_=await asyncio.wait({job},timeout=1)
                    if not done and (not valid() or not self.manager.is_admin(await lookup(owner),owner)):
                        r["cancel"]=True
                await asyncio.shield(job)
            finally:
                if not job.done():
                    r["cancel"]=True
                    await asyncio.gather(job,return_exceptions=True)
            if valid() and self.manager.is_admin(await lookup(owner),owner):
                status,message="passed","Reviewed steps completed. Temporary output removed. No runtime, browser check or publication."
            else:r["cancel"]=True
        except md.BuildFailed as exc:
            message=str(exc)
            if any(x.startswith("pytest · exit 1") for x in r["results"]):
                message="Fix failing assertions in backend/tests or the implementation, save and review again."
            elif "pytest · exit 5" in r["results"]:
                message="No pytest tests collected. Add test_ functions in backend/tests/test_app.py."
            elif any("timeout" in x for x in r["results"]):
                message="A worker step exceeded 240 seconds. Reduce the workload before testing again."
            elif any(x.startswith("pytest · exit ") and not x.endswith(" 0") for x in r["results"]):
                message="Check backend test imports, fixtures and collection under backend/tests."
            elif any(x.startswith("Vite build · exit ") and not x.endswith(" 0") for x in r["results"]):
                message="Check frontend/index.html, module paths, Vite config and pinned imports. Build must produce dist/index.html."
            elif any(x.startswith("npm offline · exit ") and not x.endswith(" 0") for x in r["results"]):
                message="Offline npm install failed. Match the approved versions and check the lock against the audited cache."
        except PermissionError:
            r["cancel"]=True
        except Exception:
            pass
        finally:
            if r.get("cancel"):status,message="cancelled","Stopped by the owner, an access change or checkpoint drift."
            r.update(status=status,message=message)
