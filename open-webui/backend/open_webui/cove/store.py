"""Non-secret metadata, workspace file and checkpoint storage for Cove on Open WebUI.

Layout under ``root`` (default ``DATA_DIR/cove``):
  state.json                                      (metadata only — never secrets)
  workspaces/{owner_id}/{project_id}/workspace/   (live project files)
  workspaces/{owner_id}/{project_id}/original/    (first snapshot before first build)
  workspaces/{owner_id}/{project_id}/checkpoints/{rev}/files/   (immutable snapshots)
  workspaces/{owner_id}/{project_id}/checkpoints/{rev}/manifest.json

Project files and metadata are strictly scoped by ``owner_id == user.id`` on every
operation; admins cannot read another user's workspace through these endpoints.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .paths import BLOCKED_PARTS, PREVIEW_EXTENSIONS, clean_relative_path, confined_path, validate_id

MAX_FILE_BYTES = 2_000_000
MAX_UPLOAD_FILES = 10
MAX_UPLOAD_BYTES = 1_200_000
MAX_MESSAGES = 200


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _defaults() -> dict[str, Any]:
    return {
        'version': 1,
        'projects': {},
        'jobs': {},
        'operations': {},
        'prefs': {},
    }


class DuplicateOperationError(Exception):
    def __init__(self, existing_job_id: str | None = None):
        super().__init__('operation_id was already used with a different payload')
        self.existing_job_id = existing_job_id


class CoveWorkspaceStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / 'state.json'
        self._lock = threading.RLock()
        self._state = self._load()

    def _load(self) -> dict[str, Any]:
        state = _defaults()
        if self.state_path.is_file():
            try:
                loaded = json.loads(self.state_path.read_text(encoding='utf-8'))
                if isinstance(loaded, dict):
                    for key in state:
                        if isinstance(loaded.get(key), type(state[key])):
                            state[key] = loaded[key]
            except (OSError, ValueError):
                pass
        return state

    def _save_locked(self) -> None:
        fd, tmp = tempfile.mkstemp(prefix='cove-state-', suffix='.tmp', dir=str(self.root))
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                json.dump(self._state, fh, ensure_ascii=False, indent=1)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.state_path)
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass

    # ----- Ownership & directories -----

    def project_dir(self, owner_id: str, project_id: str) -> Path:
        uid = validate_id(owner_id, 'user id')
        pid = validate_id(project_id, 'project id')
        base = (self.root / 'workspaces' / uid / pid).resolve()
        base.relative_to(self.root)
        return base

    def workspace_dir(self, owner_id: str, project_id: str) -> Path:
        return self.project_dir(owner_id, project_id) / 'workspace'

    def _get_project_record_locked(self, owner_id: str, project_id: str) -> dict[str, Any] | None:
        project = self._state['projects'].get(project_id)
        if project is None or project.get('owner_id') != owner_id or project.get('deleted_at'):
            return None
        return project

    def get_project(self, owner_id: str, project_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._get_project_record_locked(owner_id, project_id)
            return self._public_project(rec, owner_id) if rec else None

    def create_project(
        self,
        owner_id: str,
        *,
        title: str,
        mode: str,
        engine: str,
        profile: str,
        entry: str | None = None,
    ) -> dict[str, Any]:
        owner_id = validate_id(owner_id, 'user id')
        pid = uuid4().hex
        pdir = self.project_dir(owner_id, pid)
        for sub in ('workspace', 'original', 'checkpoints'):
            (pdir / sub).mkdir(parents=True, exist_ok=True)
        now = utc_now_iso()
        rec = {
            'id': pid,
            'owner_id': owner_id,
            'title': (title or 'Untitled')[:80],
            'mode': mode,
            'engine': engine,
            'profile': profile,
            'entry': entry or 'index.html',
            'busy': False,
            'pendingPreview': False,
            'messages': [],
            'handoff': None,
            'retryKey': None,
            'entryChosen': False,
            'created_at': now,
            'updated_at': now,
        }
        with self._lock:
            self._state['projects'][pid] = rec
            self._save_locked()
        return self.get_project(owner_id, pid)  # type: ignore

    def _public_project(self, rec: dict[str, Any], owner_id: str) -> dict[str, Any]:
        pid = rec['id']
        files = self.list_files(owner_id, pid)
        messages = list(rec.get('messages') or [])
        last_assistant = next((m for m in reversed(messages) if m.get('role') == 'assistant'), None)
        last = last_assistant or (messages[-1] if messages else None)
        # Handoff checkpoint nonce/rev from stored checkpoint metadata.
        handoff = None
        h = rec.get('handoff') or {}
        if h.get('nonce'):
            cp = self.checkpoint_manifest(owner_id, pid, str(h['rev']))
            handoff = {'nonce': h['nonce'], 'rev': h['rev'], 'reason': h.get('reason') or '', 'exists': cp is not None}
        review = copy.deepcopy(rec.get('deploymentReview'))
        if isinstance(review, dict) and review.get('status') in ('pending-review', 'approved-awaiting-deployer'):
            revision = (rec.get('checkpoints') or [{}])[-1].get('rev')
            if review.get('revision') != revision:
                review = {**review, 'status': 'stale'}
        out = {
            'id': pid,
            'title': rec.get('title'),
            'mode': rec.get('mode'),
            'engine': rec.get('engine'),
            'profile': rec.get('profile'),
            'entry': rec.get('entry'),
            'entryChosen': bool(rec.get('entryChosen')),
            'busy': bool(rec.get('busy')),
            'pendingPreview': bool(rec.get('pendingPreview')),
            'hostDiagnosticsEnabled': rec.get('hostDiagnosticsEnabled') is True,
            'deploymentReview': review,
            'messages': messages,
            'last': last,
            'files': [{'name': f['name'], 'path': f['name'], 'size': f['size']} for f in files],
            'handoff': handoff,
            'retryKey': rec.get('retryKey'),
            'createdAt': rec.get('created_at'),
            'updatedAt': rec.get('updated_at'),
            'checkpoints': rec.get('checkpoints', [])[-10:],
        }
        return out

    def update_project(self, owner_id: str, project_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            'title', 'entry', 'entryChosen', 'busy', 'pendingPreview', 'handoff',
            'retryKey', 'profile', 'engine', 'lastJobId', 'hostDiagnosticsEnabled',
        }
        with self._lock:
            rec = self._get_project_record_locked(owner_id, project_id)
            if rec is None:
                return None
            if patch.get('busy') is True:
                self._invalidate_review(rec)
            for k, v in patch.items():
                if k in allowed:
                    rec[k] = v
            rec['updated_at'] = utc_now_iso()
            self._save_locked()
        return self.get_project(owner_id, project_id)

    @staticmethod
    def _invalidate_review(rec):
        if (rec.get('deploymentReview') or {}).get('status') in ('pending-review', 'approved-awaiting-deployer'):
            rec['deploymentReview'] = {**rec['deploymentReview'], 'status': 'stale'}

    def commit_review(self, owner_id, project_id, previous, record):
        """Compare and commit after potentially slow file hashing outside the lock."""
        with self._lock:
            rec = self._get_project_record_locked(owner_id, project_id)
            if not rec or rec.get('mode') != 'code':
                raise FileNotFoundError('Owned Code workspace not found.')
            latest = (rec.get('checkpoints') or [{}])[-1].get('rev')
            if (rec.get('busy') or latest != record['revision']
                    or rec.get('deploymentReview') != previous):
                raise ValueError('Project or request changed. Review the latest checkpoint again.')
            if previous != record:
                rec['deploymentReview'] = copy.deepcopy(record)
                try:
                    self._save_locked()
                except Exception:
                    rec['deploymentReview'] = previous
                    raise

    def append_message(self, owner_id: str, project_id: str, message: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            rec = self._get_project_record_locked(owner_id, project_id)
            if rec is None:
                return None
            msg = {
                'id': message.get('id') or uuid4().hex[:12],
                'role': message.get('role', 'assistant'),
                'text': str(message.get('text') or ''),
                'time': utc_now_iso(),
            }
            for optional in ('error', 'model', 'modelRequested', 'engine', 'tools', 'failureKind', 'uploads', 'codeStatus', 'validation', 'attemptedModels', 'handoffs', 'executionMode', 'cliVersion', 'fixture'):
                if message.get(optional) is not None:
                    msg[optional] = message[optional]
            rec['messages'] = (rec.get('messages') or [])[-(MAX_MESSAGES - 1):] + [msg]
            rec['updated_at'] = utc_now_iso()
            self._save_locked()
            return msg

    def _count_files_fast(self, owner_id: str, project_id: str, limit: int = 2000) -> int:
        workspace = self.workspace_dir(owner_id, project_id)
        if not workspace.is_dir():
            return 0
        count = 0
        stack = [workspace]
        while stack and count < limit:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        name = entry.name
                        if name in BLOCKED_PARTS or name.startswith('.env'):
                            continue
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                count += 1
                                if count >= limit:
                                    return count
                        except OSError:
                            continue
            except OSError:
                continue
        return count

    def list_projects(self, owner_id: str, mode: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = [
                rec for rec in self._state['projects'].values()
                if rec.get('owner_id') == owner_id and not rec.get('deleted_at') and (mode is None or rec.get('mode') == mode)
            ]
            items.sort(key=lambda r: str(r.get('updated_at')), reverse=True)
            rows = [
                {
                    'id': r['id'],
                    'title': r.get('title'),
                    'mode': r.get('mode'),
                    'engine': r.get('engine'),
                    'profile': r.get('profile'),
                    'busy': bool(r.get('busy')),
                    'entry': r.get('entry'),
                    'updatedAt': r.get('updated_at'),
                }
                for r in items
            ]
        # Count workspace files outside the global metadata lock to avoid blocking concurrent requests.
        for row in rows:
            row['fileCount'] = self._count_files_fast(owner_id, row['id'])
        return rows

    def delete_project(self, owner_id: str, project_id: str) -> bool:
        with self._lock:
            rec = self._get_project_record_locked(owner_id, project_id)
            if rec is None or rec.get('mode') != 'code':
                return False
            if rec.get('busy'):
                raise RuntimeError('Stop this build before deleting it.')
            uid = validate_id(owner_id, 'user id')
            pid = validate_id(project_id, 'project id')
            # Never follow symlinks or move any directory except this project's own.
            pdir = confined_path(self.root, f'workspaces/{uid}/{pid}')
            trash = confined_path(self.root, f'deleted-projects/{uid}/{pid}')
            if trash.exists():
                raise ValueError('A deleted copy already exists; contact an administrator.')
            trash.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            moved = False
            if pdir.exists():
                if not pdir.is_dir():
                    raise ValueError('Project workspace is not a directory.')
                os.replace(pdir, trash)
                moved = True
            rec['deleted_at'] = utc_now_iso()
            try:
                self._save_locked()
            except Exception:
                rec.pop('deleted_at', None)
                if moved:
                    os.replace(trash, pdir)
                raise
            return True

    # ----- Idempotency ledger -----

    def begin_operation(self, operation_id: str, job_id: str, payload_hash: str, kind: str, project_id: str, owner_id: str) -> tuple[str, bool]:
        with self._lock:
            existing = self._state['operations'].get(operation_id)
            if existing is not None:
                if existing.get('hash') != payload_hash:
                    raise DuplicateOperationError(existing.get('job_id'))
                return str(existing['job_id']), False
            self._state['operations'][operation_id] = {
                'hash': payload_hash,
                'job_id': job_id,
                'kind': kind,
                'project_id': project_id,
                'owner_id': owner_id,
                'created_at': utc_now_iso(),
            }
            # Cap ledger size so long-running workspaces never grow unbounded.
            if len(self._state['operations']) > 5000:
                oldest = sorted(self._state['operations'].items(), key=lambda kv: kv[1].get('created_at', ''))[:1000]
                for k, _ in oldest:
                    self._state['operations'].pop(k, None)
            self._state['jobs'][job_id] = {
                'id': job_id,
                'kind': kind,
                'project_id': project_id,
                'owner_id': owner_id,
                'status': 'running',
                'started_at': utc_now_iso(),
            }
            if len(self._state['jobs']) > 1000:
                finished = [
                    (k, v) for k, v in self._state['jobs'].items()
                    if v.get('status') != 'running'
                ]
                finished.sort(key=lambda kv: str(kv[1].get('started_at', '')))
                for k, _ in finished[: max(0, len(self._state['jobs']) - 800)]:
                    self._state['jobs'].pop(k, None)
            self._save_locked()
            return job_id, True

    def get_job_record(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            j = self._state['jobs'].get(job_id)
            return dict(j) if j else None

    def get_operation(self, operation_id: str) -> dict[str, Any] | None:
        with self._lock:
            op = self._state['operations'].get(operation_id)
            return dict(op) if op else None

    def get_job_by_operation(self, operation_id: str) -> str | None:
        with self._lock:
            op = self._state['operations'].get(operation_id)
            return str(op['job_id']) if op else None

    def update_job_record(self, job_id: str, patch: dict[str, Any]) -> None:
        with self._lock:
            j = self._state['jobs'].get(job_id)
            if j is not None:
                j.update(patch)
                self._save_locked()

    # ----- Preferences (selected profile per mode, per user) -----

    def get_pref(self, user_id: str, mode: str, default: str | None = None) -> str | None:
        with self._lock:
            return (self._state['prefs'].get(user_id) or {}).get(mode, default)

    def set_pref(self, user_id: str, mode: str, profile: str | None) -> None:
        with self._lock:
            self._state['prefs'].setdefault(user_id, {})[mode] = profile
            self._save_locked()

    # ----- Files, uploads and confined access -----

    def list_files(self, owner_id: str, project_id: str) -> list[dict[str, Any]]:
        workspace = self.workspace_dir(owner_id, project_id)
        if not workspace.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for p in sorted(workspace.rglob('*')):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                rel = p.relative_to(workspace)
            except ValueError:
                continue
            parts = rel.parts
            if any(part in BLOCKED_PARTS or part.startswith('.env') for part in parts):
                continue
            out.append({'name': rel.as_posix(), 'size': p.stat().st_size})
            if len(out) >= 2000:
                break
        return out

    def read_file_text(self, owner_id: str, project_id: str, name: str) -> tuple[str, int]:
        workspace = self.workspace_dir(owner_id, project_id)
        target = confined_path(workspace, name, must_exist=True)
        size = target.stat().st_size
        raw = target.read_bytes()[:MAX_FILE_BYTES]
        return raw.decode('utf-8', errors='replace'), size

    def read_checkpoint_file_text(self, owner_id: str, project_id: str, rev: str, name: str, *, max_bytes: int = 200_000) -> tuple[str, int]:
        if not rev or rev == 'current':
            raise ValueError('An explicit saved checkpoint revision is required.')
        base = self.snapshot_base_dir(owner_id, project_id, rev)
        target = confined_path(base, name, must_exist=True)
        size = target.stat().st_size
        if size > max_bytes:
            raise ValueError(f'Checkpoint file exceeds the {max_bytes // 1000} KB text comparison limit.')
        raw = target.read_bytes()
        if b'\x00' in raw:
            raise ValueError('Binary files cannot be compared as text.')
        return raw.decode('utf-8', errors='replace'), size

    def read_file_bytes(self, owner_id: str, project_id: str, name: str, base: Path | None = None) -> tuple[bytes, str]:
        root = base if base is not None else self.workspace_dir(owner_id, project_id)
        target = confined_path(root, name, must_exist=True)
        data = target.read_bytes()
        if len(data) > MAX_FILE_BYTES * 4:
            raise ValueError('File too large for inline download.')
        rel = target.relative_to(root.resolve()).as_posix()
        return data, rel

    @staticmethod
    def _safe_upload_name(raw_name: str) -> str:
        base = os.path.basename(str(raw_name).replace('\\', '/'))
        name = re.sub(r'[^A-Za-z0-9._-]', '_', base).lstrip('.')
        if not name or name.startswith('.'):
            name = f'file_{name or "data"}'
        name = name[:100]
        if '..' in name or not name[0].isalnum():
            name = 'f_' + name
        return name

    def save_uploads(self, owner_id: str, project_id: str, uploads: list[dict[str, Any]]) -> list[str]:
        if not uploads:
            return []
        if len(uploads) > MAX_UPLOAD_FILES:
            raise ValueError(f'Attach at most {MAX_UPLOAD_FILES} files per request.')
        saved: list[str] = []
        workspace = self.workspace_dir(owner_id, project_id)
        for up in uploads:
            raw_b64 = str(up.get('data') or '')
            try:
                content = base64.b64decode(raw_b64, validate=True)
            except Exception:
                raise ValueError('Attachment data must be valid base64.') from None
            if len(content) > MAX_UPLOAD_BYTES:
                raise ValueError(f'Attachment exceeds the {MAX_UPLOAD_BYTES} byte limit.')
            name = self._safe_upload_name(str(up.get('name') or 'file.txt'))
            rel = f'uploads/{uuid4().hex[:6]}-{name}'
            target = confined_path(workspace, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            saved.append(rel)
        return saved

    def set_entry(self, owner_id: str, project_id: str, entry: str) -> dict[str, Any]:
        rel = clean_relative_path(entry)
        if not rel.lower().endswith(('.html', '.htm')):
            raise ValueError('Preview entry must be an .html file in the workspace.')
        workspace = self.workspace_dir(owner_id, project_id)
        confined_path(workspace, rel, must_exist=True)
        result = self.update_project(owner_id, project_id, {'entry': rel, 'entryChosen': True})
        if result is None:
            raise KeyError('Project not found')
        return result

    def find_entry(self, owner_id: str, project_id: str, base: Path | None = None) -> str:
        base_dir = (base if base is not None else self.workspace_dir(owner_id, project_id)).resolve()
        project = self.get_project(owner_id, project_id)
        preferred = (project or {}).get('entry')
        if preferred:
            try:
                rel = clean_relative_path(preferred)
                if rel.lower().endswith(('.html', '.htm')) and confined_path(base_dir, rel).is_file():
                    return rel
            except (ValueError, OSError):
                pass
        root_index = base_dir / 'index.html'
        if root_index.is_file() and not root_index.is_symlink():
            return 'index.html'
        htmls = []
        for p in base_dir.rglob('*.html'):
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(base_dir)
            if any(part in BLOCKED_PARTS for part in rel.parts):
                continue
            htmls.append((len(rel.parts), rel.as_posix()))
        if htmls:
            htmls.sort()
            return htmls[0][1]
        raise FileNotFoundError('No HTML entry file exists in this workspace yet.')

    # ----- Checkpoints & snapshots -----

    def _copy_tree_files(self, src: Path, dst: Path) -> list[dict[str, Any]]:
        manifest: list[dict[str, Any]] = []
        dst.mkdir(parents=True, exist_ok=True)
        for p in sorted(src.rglob('*')):
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(src)
            if any(part in BLOCKED_PARTS or part.startswith('.env') for part in rel.parts):
                continue
            dest = dst.joinpath(*rel.parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest)
            h = hashlib.sha256()
            size = 0
            with open(dest, 'rb') as fh:
                for chunk in iter(lambda: fh.read(262144), b''):
                    h.update(chunk)
                    size += len(chunk)
            manifest.append({
                'name': rel.as_posix(),
                'size': size,
                'sha256': h.hexdigest(),
            })
        return manifest

    def save_checkpoint(self, owner_id: str, project_id: str, label: str = 'checkpoint', extra: dict[str, Any] | None = None) -> dict[str, Any]:
        rev = uuid4().hex[:16]
        pdir = self.project_dir(owner_id, project_id)
        workspace = pdir / 'workspace'
        cp_root = pdir / 'checkpoints' / rev
        tmp_dir = pdir / 'checkpoints' / f'.tmp-{rev}'
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        files = self._copy_tree_files(workspace, tmp_dir / 'files')
        manifest = {
            'rev': rev,
            'created_at': utc_now_iso(),
            'label': label,
            'files': files,
            **(extra or {}),
        }
        (tmp_dir / 'manifest.json').write_text(json.dumps(manifest, indent=1), encoding='utf-8')
        os.replace(tmp_dir, cp_root)
        summary = {'rev': rev, 'label': label, 'createdAt': manifest['created_at'], 'fileCount': len(files)}
        with self._lock:
            rec = self._get_project_record_locked(owner_id, project_id)
            if rec is not None:
                self._invalidate_review(rec)
                rec['checkpoints'] = (rec.get('checkpoints') or [])[-39:] + [summary]
                self._save_locked()
        return {'summary': summary, 'manifest': manifest}

    def save_original_snapshot(self, owner_id: str, project_id: str) -> None:
        orig = self.project_dir(owner_id, project_id) / 'original'
        marker = orig / '.saved'
        if marker.exists():
            return
        orig_files = orig / 'files'
        if orig_files.exists():
            shutil.rmtree(orig_files, ignore_errors=True)
        self._copy_tree_files(self.workspace_dir(owner_id, project_id), orig_files)
        marker.write_text(utc_now_iso(), encoding='utf-8')

    def checkpoint_manifest(self, owner_id: str, project_id: str, rev: str) -> dict[str, Any] | None:
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', rev or ''):
            return None
        manifest_path = self.project_dir(owner_id, project_id) / 'checkpoints' / rev / 'manifest.json'
        if not manifest_path.is_file():
            return None
        try:
            return json.loads(manifest_path.read_text(encoding='utf-8'))
        except ValueError:
            return None

    def snapshot_base_dir(self, owner_id: str, project_id: str, rev: str | None) -> Path:
        if not rev or rev == 'current':
            return self.workspace_dir(owner_id, project_id)
        manifest = self.checkpoint_manifest(owner_id, project_id, rev)
        if manifest is None:
            raise FileNotFoundError('Checkpoint not found for this project.')
        return self.project_dir(owner_id, project_id) / 'checkpoints' / rev / 'files'

    def latest_checkpoint_rev(self, owner_id: str, project_id: str) -> str | None:
        cps = (self.get_project(owner_id, project_id) or {}).get('checkpoints') or []
        return str(cps[-1]['rev']) if cps else None

    def recover_missing_files(self, owner_id: str, project_id: str, rev: str) -> None:
        """Resume from the pinned revision without overwriting newer workspace edits."""
        manifest = self.checkpoint_manifest(owner_id, project_id, rev)
        if not manifest or manifest.get('rev') != rev:
            raise ValueError('The resume checkpoint is unavailable.')
        base = self.snapshot_base_dir(owner_id, project_id, rev)
        workspace = self.workspace_dir(owner_id, project_id)
        missing = []
        for item in manifest['files']:
            name = clean_relative_path(item['name'])
            dest = confined_path(workspace, name)
            if dest.exists():
                if not dest.is_file():
                    raise ValueError('Checkpoint path conflict.')
                continue
            source = confined_path(base, name, must_exist=True)
            with source.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != item['sha256']:
                    raise ValueError('Checkpoint integrity check failed.')
            missing.append((source, dest))
        for source, dest in missing:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as out:
                tmp = Path(out.name)
            try:
                shutil.copyfile(source, tmp)
                # Publish only if an edit has not won the race.
                if os.name == 'nt':
                    os.rename(tmp, dest)  # Windows rename rejects an existing destination.
                else:
                    os.link(tmp, dest)
            finally:
                tmp.unlink(missing_ok=True)

    def restore_checkpoint(self, owner_id: str, project_id: str, rev: str) -> list[dict[str, Any]]:
        base = self.snapshot_base_dir(owner_id, project_id, rev)
        workspace = self.workspace_dir(owner_id, project_id).resolve()
        if workspace.exists():
            for child in list(workspace.iterdir()):
                if child.name in BLOCKED_PARTS:
                    continue
                # Only touch regular entries directly inside our confined workspace.
                if child.is_symlink() or child.is_file():
                    child.unlink(missing_ok=True)
                elif child.is_dir():
                    shutil.rmtree(child)
        return self._copy_tree_files(base, workspace)

    def zip_bytes(self, owner_id: str, project_id: str, base: Path, label: str) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            for p in sorted(base.rglob('*')):
                if p.is_symlink() or not p.is_file():
                    continue
                rel = p.relative_to(base)
                if any(part in BLOCKED_PARTS or part.startswith('.env') for part in rel.parts):
                    continue
                zf.writestr(rel.as_posix(), p.read_bytes())
        return buf.getvalue()

    def preview_file(self, owner_id: str, project_id: str, rev: str | None, asset_path: str) -> tuple[bytes, str, str]:
        """Return (bytes, mime_type, entry_relative_path) for a /deploy preview asset.

        When ``asset_path`` is empty or points to a directory, serve the chosen entry.
        Relative CSS/JS/image links inside HTML resolve naturally because the HTML
        is served from its exact workspace-relative location inside the snapshot.
        """
        base = self.snapshot_base_dir(owner_id, project_id, rev)
        suffix = (asset_path or '').strip()
        is_root = suffix in ('', '/')
        clean = '' if is_root else clean_relative_path(suffix)
        if clean:
            candidate = confined_path(base, clean)
            if candidate.is_dir():
                return self.preview_file(owner_id, project_id, rev, f'{clean.rstrip("/")}/index.html')
            rel_posix = candidate.relative_to(base.resolve()).as_posix()
        else:
            rel_posix = ''
        if is_root or not rel_posix:
            rel_posix = self.find_entry(owner_id, project_id, base)
        ext = Path(rel_posix).suffix.lower()
        if ext not in PREVIEW_EXTENSIONS:
            raise ValueError(f'File type "{ext or "none"}" is not allowed in /deploy previews.')
        target = confined_path(base, rel_posix, must_exist=True)
        return target.read_bytes(), PREVIEW_EXTENSIONS[ext], rel_posix
