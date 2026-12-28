"""Approval-gated release requests, deliberately WITHOUT host execution.

A model may propose cove-deploy.json inside the coding workspace. Only the
authenticated owning administrator can review/approve a reviewed checkpoint.
The resulting request is an explicit handoff to a trusted host deployer;
it never runs model-authored shell strings, installs dependencies or opens ports.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from uuid import uuid4
from pathlib import Path
from typing import Any

from .paths import clean_relative_path, confined_path, validate_id
from .store import utc_now_iso

PLAN = 'cove-deploy.json'
MAX_PLAN_BYTES = 16_384
MAX_FILES = 5_000
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_BYTES = 120 * 1024 * 1024
RUNTIMES = {'static', 'python-fastapi', 'node-web'}
FIELDS = {'version', 'runtime', 'summary', 'build', 'start', 'healthPath', 'access', 'authentication', 'hostDiagnostics', 'testEvidence'}

# Instructions are informative only. The agent cannot approve the plan.
AGENT_HINT = (
    "[MacNAS Test / build] The coding sandbox may lack pip/npm. Save the project and direct the owner "
    "to Test / build in Code for an approval-only offline check, independent of deployment. No deploy file needed. "
    "For Python provide requirements.txt, backend/main.py and real pytest tests in backend/tests/test_*.py. "
    "For Vite use frontend/index.html, frontend/package.json, build script vite build, exact cached versions only: "
    "vite 6.4.6, react/react-dom 18.3.1, @vitejs/plugin-react 4.7.0, typescript 5.9.3, axios 1.23.0, recharts 2.15.4. "
    "Do not claim checks ran without evidence. "
    "[Cove deployment workflow] If the user requests deploying or LAN access, prepare "
    "the actual project files, run available isolated tests, and create cove-deploy.json "
    "at the workspace root. Format: {\"version\":1,\"runtime\":\"python-fastapi\","
    "\"summary\":\"what the app does\",\"build\":[\"exact proposed commands\"],"
    "\"start\":\"exact proposed command\",\"healthPath\":\"/health\","
    "\"access\":\"private-lan\",\"authentication\":\"required\","
    "\"hostDiagnostics\":false,\"testEvidence\":\"actual test results and limitations\"}. "
    "Runtime may also be static or node-web. Do not include secrets, root, arbitrary host "
    "operations or public exposure. Build/start strings are proposals only, not executable "
    "permissions. If deployment is not requested, do not create this file. Tell the user "
    "to review the prepared deployment in Cove; do not claim host deployment succeeded. "
    "Only the authenticated administrator may approve, then a trusted host deployer "
    "must independently validate and publish. Where the managed worker is enabled, it uses "
    "fixed isolated recipes rather than executing build/start proposals. For the managed FastAPI recipe "
    "use root requirements.txt, backend/main.py exporting app, backend/tests, and optional frontend/package.json "
    "with Vite build producing frontend/dist/index.html. Make frontend API URLs relative (./api/overview), "
    "not host-absolute, so the private capability path works. Generate valid JSON using a JSON serializer "
    "and run python -m json.tool cove-deploy.json before claiming ready. Host diagnostics for published apps "
     "are available only with hostDiagnostics true and active administrator consent via relative "
    "./api/cove/host-diagnostics; use that fixed read-only snapshot and never claim isolated psutil readings "
    "are host metrics. Static uses root index.html "
    "or Vite frontend. Managed dependencies install offline from operator-approved caches, so cache misses "
    "are reported honestly. Existing workspace command isolation remains."
)


def _text(value, name, limit=1024):
    if not isinstance(value, str) or len(value) > limit or not value.strip() or any(unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for c in value):
        raise ValueError(f'Invalid deployment plan {name}.')
    return value.strip()


def _parse(raw):
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError('Duplicate field.')
        return dict(pairs)
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise ValueError('Expected valid UTF-8 JSON with unique fields.') from None


def validate_plan(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_PLAN_BYTES:
        raise ValueError('Deployment plan is too large.')
    d = _parse(raw)
    if not isinstance(d, dict) or set(d) != FIELDS:
        raise ValueError('Deployment plan must contain exactly the documented fields.')
    if type(d['version']) is not int or d['version'] != 1 or not isinstance(d['runtime'], str) or d['runtime'] not in RUNTIMES:
        raise ValueError('Unsupported deployment plan version/runtime.')
    if d['access'] != 'private-lan' or d['authentication'] != 'required':
        raise ValueError('Deployment must be private LAN and require authentication.')
    if type(d['hostDiagnostics']) is not bool:
        raise ValueError('hostDiagnostics must be a boolean.')
    path = _text(d['healthPath'], 'healthPath', 160)
    if not re.fullmatch(r'/[a-zA-Z0-9_./-]*', path) or '//' in path or set(path.split('/')) & {'.', '..'}:
        raise ValueError('Health path must be a local absolute path without query, traversal or host.')
    build = d['build']
    if not isinstance(build, list) or len(build) > 12:
        raise ValueError('Build must be a list of up to twelve proposed commands.')
    return {**d, 'summary': _text(d['summary'], 'summary', 500),
            'build': [_text(x, 'build command') for x in build],
            'start': _text(d['start'], 'start command'),
            'healthPath': path, 'testEvidence': _text(d['testEvidence'], 'test evidence', 2000)}


def _bounded_read(path, limit):
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError('Expected a regular checkpoint file.')
    with path.open('rb') as f:
        raw = f.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Checkpoint metadata exceeds size limit.')
    return raw


def _inventory(base, names):
    # Inspect every entry without following links or silently skipping unreadable paths.
    allowed_dirs = {p.as_posix() for name in names for p in Path(name).parents}
    pending = [base]
    seen = set()
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                f = Path(entry.path)
                name = f.relative_to(base).as_posix()
                if entry.is_dir(follow_symlinks=False) and name in allowed_dirs:
                    pending.append(f)
                elif entry.is_file(follow_symlinks=False) and name in names:
                    seen.add(name)
                else:
                    raise ValueError('Checkpoint contains unexpected files, links or directories.')
    if seen != set(names):
        raise ValueError('Checkpoint contains missing files.')


def _hash_file(path: Path, expected_size: int) -> str:
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size != expected_size:
        raise ValueError('Saved checkpoint file no longer matches manifest.')
    h = hashlib.sha256()
    total = 0
    with path.open('rb') as f:
        while True:
            chunk = f.read(128 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > expected_size:
                raise ValueError('Checkpoint changed during review.')
            h.update(chunk)
    if total != expected_size:
        raise ValueError('Checkpoint changed during review.')
    return h.hexdigest()


def reviewed_snapshot(store, owner: str, project_id: str, *, test_only=False) -> dict[str, Any]:
    project = store.get_project(owner, project_id)
    if not project or project.get('mode') != 'code':
        raise FileNotFoundError('Owned coding workspace not found.')
    if project.get('busy'):
        raise ValueError('Finish the current coding job before reviewing deployment.')
    rev = store.latest_checkpoint_rev(owner, project_id)
    if not rev:
        raise ValueError('No saved checkpoint. Build and test the project first.')
    if validate_id(rev) != rev or rev == 'current':
        raise ValueError('Invalid checkpoint revision.')
    parent = store.project_dir(owner, project_id) / 'checkpoints'
    root = parent / rev
    if parent.is_symlink() or root.is_symlink():
        raise ValueError('Invalid checkpoint root.')
    manifest = _parse(_bounded_read(root / 'manifest.json', 4 * 1024 * 1024))
    if not isinstance(manifest, dict) or manifest.get('rev') != rev:
        raise ValueError('Invalid checkpoint manifest revision.')
    base = root / 'files'
    rows = manifest.get('files')
    if not isinstance(rows, list) or not rows or len(rows) > MAX_FILES:
        raise ValueError('Checkpoint has no reviewable bounded file manifest.')
    if base.is_symlink() or not base.is_dir():
        raise ValueError('Invalid checkpoint directory.')
    verified = {}
    total = 0
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Invalid checkpoint manifest.')
        name = row.get('name')
        try:
            valid = (_text(name, 'filename', 512) == name and len(name.split('/')) <= 32
                     and clean_relative_path(name) == name and name not in verified)
        except ValueError:
            valid = False
        if not valid:
            raise ValueError('Invalid checkpoint file path.')
        size, sha = row.get('size'), row.get('sha256')
        if type(size) is not int or size < 0 or size > MAX_FILE_BYTES or not isinstance(sha, str) or not re.fullmatch(r'[a-f0-9]{64}', sha):
            raise ValueError('Invalid checkpoint file hash or size.')
        total += size
        if total > MAX_BYTES:
            raise ValueError('Checkpoint exceeds the managed release size limit.')
        verified[name] = {'name': name, 'size': size, 'sha256': sha}
    if not test_only and (PLAN not in verified or verified[PLAN]['size'] > MAX_PLAN_BYTES):
        raise ValueError('Ask Cove to prepare cove-deploy.json and save a deployment checkpoint first.')
    if not test_only and len(verified) < 2:
        raise ValueError('Save the project files alongside the deployment plan.')
    _inventory(base, verified)
    for name, row in verified.items():
        if _hash_file(confined_path(base, name, must_exist=True), row['size']) != row['sha256']:
            raise ValueError('Checkpoint hash verification failed.')
    # A failed or interrupted edit can leave newer work without a new revision.
    # Check the workspace for drift but never source operator files from it.
    workspace = store.workspace_dir(owner, project_id)
    if workspace.is_symlink() or not workspace.is_dir():
        raise ValueError('Current workspace unavailable.')
    _inventory(workspace, verified)
    for name, row in verified.items():
        if _hash_file(confined_path(workspace, name, must_exist=True), row['size']) != row['sha256']:
            raise ValueError('Workspace changed. Save a fresh deployment checkpoint.')
    if test_only:
        # Never trust, require or execute a deployment proposal for a test.
        payload = {'mode':'test-build', 'recipeVersion':1, 'projectId':project_id, 'revision':rev,
                   'files':[verified[n] for n in sorted(verified)]}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        return {**payload, 'digest':digest, 'fileCount':len(verified), 'bytes':total}
    plan_raw = _bounded_read(base / PLAN, MAX_PLAN_BYTES)
    if hashlib.sha256(plan_raw).hexdigest() != verified[PLAN]['sha256']:
        raise ValueError('Deployment plan changed during review.')
    plan = validate_plan(plan_raw)
    payload = {'projectId': project_id, 'revision': rev, 'plan': plan,
               'files': [verified[n] for n in sorted(verified)]}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()
    return {**payload, 'digest': digest, 'fileCount': len(verified), 'bytes': total}


def _matching(record, snap):
    return all(record.get(k) == v for k, v in snap.items() if k != 'files')


def review(store, owner: str, project_id: str) -> dict:
    existing = (store.get_project(owner, project_id) or {}).get('deploymentReview')
    snap = reviewed_snapshot(store, owner, project_id)
    if (existing and _matching(existing, snap) and existing.get('requestId')
            and existing.get('status') in ('pending-review', 'approved-awaiting-deployer')):
        record = existing
    else:
        record = {k: v for k, v in snap.items() if k != 'files'}
        record.update(requestId=uuid4().hex, status='pending-review', requestedAt=utc_now_iso())
    store.commit_review(owner, project_id, existing, record)
    return {**record, 'files': snap['files']}


def _request(store, owner, project_id, digest, request_id, statuses):
    project = store.get_project(owner, project_id)
    if not project or project.get('mode') != 'code':
        raise FileNotFoundError('Owned coding workspace not found.')
    record = project.get('deploymentReview') or {}
    if (project.get('busy') or record.get('status') not in statuses or not request_id
            or record.get('requestId') != request_id or record.get('digest') != digest):
        raise ValueError('Request changed or unavailable. Review the current checkpoint again.')
    return record


def approve(store, owner, project_id, digest, request_id):
    record = _request(store, owner, project_id, digest, request_id, ('pending-review',))
    snap = reviewed_snapshot(store, owner, project_id)
    if not _matching(record, snap):
        raise ValueError('Project checkpoint changed. Review the new deployment request.')
    result = {**record, 'status': 'approved-awaiting-deployer', 'approvedAt': utc_now_iso(),
              'approvedBy': owner}
    store.commit_review(owner, project_id, record, result)
    return {**result, 'files': snap['files']}


def cancel(store, owner, project_id, digest, request_id):
    record = _request(store, owner, project_id, digest, request_id,
                      ('pending-review', 'approved-awaiting-deployer'))
    result = {**record, 'status': 'cancelled', 'cancelledAt': utc_now_iso()}
    store.commit_review(owner, project_id, record, result)
    return result


def verified_handoff(store, admin, project_id, digest, request_id):
    """Trusted operator preflight only. Supply a freshly authenticated owner.
    Recheck every staged byte and current authorization before any publication.
    """
    if getattr(admin, 'role', None) != 'admin':
        raise PermissionError('Current administrator approval required.')
    owner = admin.id
    record = _request(store, owner, project_id, digest, request_id, ('approved-awaiting-deployer',))
    snap = reviewed_snapshot(store, owner, project_id)
    if not _matching(record, snap) or record.get('approvedBy') != owner or not record.get('approvedAt'):
        raise ValueError('Deployment approval cannot be verified.')
    store.commit_review(owner, project_id, record, record)
    return snap
