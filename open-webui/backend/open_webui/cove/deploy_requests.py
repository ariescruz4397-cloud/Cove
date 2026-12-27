"""Approval-gated release requests, deliberately WITHOUT host execution.

A model may propose cove-deploy.json inside the coding workspace. Only the
authenticated owning administrator can review/approve a reviewed checkpoint.
The resulting request is an explicit handoff to a trusted host deployer;
it never runs model-authored shell strings, installs dependencies or opens ports.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .paths import clean_relative_path, confined_path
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
    "must independently validate and publish. Existing workspace command isolation remains."
)


def _text(value, name, limit=1024):
    if not isinstance(value, str) or len(value) > limit or not value.strip() or '\x00' in value:
        raise ValueError(f'Invalid deployment plan {name}.')
    return value.strip()


def validate_plan(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_PLAN_BYTES:
        raise ValueError('Deployment plan is too large.')
    d = json.loads(raw.decode('utf-8'))
    if not isinstance(d, dict) or set(d) != FIELDS:
        raise ValueError('Deployment plan must contain exactly the documented fields.')
    if type(d['version']) is not int or d['version'] != 1 or not isinstance(d['runtime'], str) or d['runtime'] not in RUNTIMES:
        raise ValueError('Unsupported deployment plan version/runtime.')
    if d['access'] != 'private-lan' or d['authentication'] != 'required':
        raise ValueError('Deployment must be private LAN and require authentication.')
    if type(d['hostDiagnostics']) is not bool:
        raise ValueError('hostDiagnostics must be a boolean.')
    path = _text(d['healthPath'], 'healthPath', 160)
    if not re.fullmatch(r'/[a-zA-Z0-9_./-]*', path) or '//' in path or '..' in path.split('/'):
        raise ValueError('Health path must be a local absolute path without query, traversal or host.')
    build = d['build']
    if not isinstance(build, list) or len(build) > 12:
        raise ValueError('Build must be a list of up to twelve proposed commands.')
    return {**d, 'summary': _text(d['summary'], 'summary', 500),
            'build': [_text(x, 'build command') for x in build],
            'start': _text(d['start'], 'start command'),
            'healthPath': path, 'testEvidence': _text(d['testEvidence'], 'test evidence', 2000)}


def _hash_file(path: Path, expected_size: int) -> str:
    if path.is_symlink() or not path.is_file() or path.stat().st_size != expected_size:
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


def reviewed_snapshot(store, owner: str, project_id: str) -> dict[str, Any]:
    project = store.get_project(owner, project_id)
    if not project or project.get('mode') != 'code':
        raise FileNotFoundError('Owned coding workspace not found.')
    if project.get('busy'):
        raise ValueError('Finish the current coding job before reviewing deployment.')
    rev = store.latest_checkpoint_rev(owner, project_id)
    if not rev:
        raise ValueError('No saved checkpoint. Build and test the project first.')
    manifest = store.checkpoint_manifest(owner, project_id, rev)
    base = store.snapshot_base_dir(owner, project_id, rev)
    rows = (manifest or {}).get('files')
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
        if not isinstance(name, str) or clean_relative_path(name) != name or name in verified:
            raise ValueError('Invalid checkpoint file path.')
        size, sha = row.get('size'), row.get('sha256')
        if type(size) is not int or size < 0 or size > MAX_FILE_BYTES or not isinstance(sha, str) or not re.fullmatch(r'[a-f0-9]{64}', sha):
            raise ValueError('Invalid checkpoint file hash or size.')
        total += size
        if total > MAX_BYTES:
            raise ValueError('Checkpoint exceeds the managed release size limit.')
        path = confined_path(base, name, must_exist=True)
        if _hash_file(path, size) != sha:
            raise ValueError('Checkpoint hash verification failed.')
        verified[name] = {'name': name, 'size': size, 'sha256': sha}
    if PLAN not in verified or verified[PLAN]['size'] > MAX_PLAN_BYTES:
        raise ValueError('Ask Cove to prepare cove-deploy.json and save a deployment checkpoint first.')
    plan_raw = confined_path(base, PLAN, must_exist=True).read_bytes()
    if hashlib.sha256(plan_raw).hexdigest() != verified[PLAN]['sha256']:
        raise ValueError('Deployment plan changed during review.')
    # Refuse files omitted from manifest, including links; never include workspace contents
    # outside the approved immutable checkpoint in the operator handoff.
    actual = set()
    for f in base.rglob('*'):
        if f.is_symlink():
            raise ValueError('Checkpoint contains a symbolic link.')
        if f.is_file():
            actual.add(f.relative_to(base).as_posix())
        if len(actual) > MAX_FILES:
            raise ValueError('Too many checkpoint files.')
    if actual != set(verified):
        raise ValueError('Checkpoint contains unverified files.')
    plan = validate_plan(plan_raw)
    payload = {'projectId': project_id, 'revision': rev, 'plan': plan,
               'files': [verified[n] for n in sorted(verified)]}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()
    return {**payload, 'digest': digest, 'fileCount': len(verified), 'bytes': total}


def review(store, owner: str, project_id: str) -> dict:
    snap = reviewed_snapshot(store, owner, project_id)
    project = store.get_project(owner, project_id)
    existing = project.get('deploymentReview') or {}
    if existing.get('digest') == snap['digest'] and existing.get('status') in ('pending-review', 'approved-awaiting-deployer'):
        return existing
    record = {k: v for k, v in snap.items() if k != 'files'}
    record.update(status='pending-review', requestedAt=utc_now_iso())
    store.update_project(owner, project_id, {'deploymentReview': record})
    return record


def approve(store, owner: str, project_id: str, digest: str) -> dict:
    project = store.get_project(owner, project_id)
    if not project:
        raise FileNotFoundError('Owned coding workspace not found.')
    record = project.get('deploymentReview') or {}
    if record.get('status') != 'pending-review' or record.get('digest') != digest:
        raise ValueError('Review the exact current deployment request before approving.')
    snap = reviewed_snapshot(store, owner, project_id)
    if snap['digest'] != digest:
        raise ValueError('Project checkpoint changed. Review the new deployment request.')
    result = {**record, 'status': 'approved-awaiting-deployer', 'approvedAt': utc_now_iso(),
              'approvedBy': owner}
    store.update_project(owner, project_id, {'deploymentReview': result})
    return result


def cancel(store, owner: str, project_id: str, digest: str) -> dict:
    project = store.get_project(owner, project_id)
    if not project or project.get('mode') != 'code':
        raise FileNotFoundError('Owned coding workspace not found.')
    record = project.get('deploymentReview') or {}
    if record.get('digest') != digest or record.get('status') not in ('pending-review', 'approved-awaiting-deployer'):
        raise ValueError('No matching outstanding deployment request.')
    result = {**record, 'status': 'cancelled', 'cancelledAt': utc_now_iso()}
    store.update_project(owner, project_id, {'deploymentReview': result})
    return result
