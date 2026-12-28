"""Cove job orchestration on Open WebUI: isolated worker processes, checkpoints, locks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any, AsyncIterator, Callable
from uuid import uuid4

from .adapter import FccAdapterError, FccPrivateAdapter
from .config import COVE_ENGINES, cove_data_root, cove_sandbox_timeout, cove_worker_timeout
from .paths import validate_id, confined_path
from .sandbox import clean_subprocess_env
from .cli_runner import OfficialCliEngineRunner
from .host_diagnostics import requested as diagnostics_requested, permitted as diagnostics_permitted
from .deploy_requests import AGENT_HINT
from .store import CoveWorkspaceStore, DuplicateOperationError, utc_now_iso

WORKER_SCRIPT = Path(__file__).resolve().parent / 'worker.py'


class CoveServiceError(Exception):
    def __init__(self, status_code: int, code: str, message: str, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}


@dataclass
class JobState:
    job_id: str
    project_id: str
    owner_id: str
    engine: str
    model: str
    kind: str
    status: str = 'running'
    proc: asyncio.subprocess.Process | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    live_text: str = ''
    live_tools: list[dict[str, Any]] = field(default_factory=list)
    final: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    stop_requested: bool = False
    cli_meta: dict[str, Any] = field(default_factory=dict)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    queues: list[asyncio.Queue] = field(default_factory=list)

    def publish(self, event: dict[str, Any]) -> None:
        if len(self.events) < 4000:
            self.events.append(event)
        for q in list(self.queues):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass


def normalize_route_model(model: str | None, profile: str | None = None) -> str:
    raw = (model or '').strip()
    if not raw and profile:
        p = profile.strip()
        if p.startswith('model:') and not p.startswith('cove:model:'):
            raw = 'cove:model:' + p[len('model:'):]
        elif p.startswith('combo:') and not p.startswith('cove:combo:'):
            raw = 'cove:combo:' + p[len('combo:'):]
        else:
            raw = p
    return raw


class _AssetRefParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        d = dict(attrs)
        if tag == 'script' and d.get('src'):
            self.refs.append(('script', str(d['src'])))
        if tag == 'link' and d.get('href') and (d.get('rel') in ('stylesheet', 'icon') or 'stylesheet' in str(d.get('rel'))):
            self.refs.append(('link', str(d['href'])))
        if tag == 'img' and d.get('src'):
            self.refs.append(('img', str(d['src'])))


def static_preview_check(store: CoveWorkspaceStore, owner_id: str, project_id: str, base: Path) -> dict[str, Any]:
    """Honest offline preview validation: entry existence and local asset resolution."""
    try:
        entry = store.find_entry(owner_id, project_id, base)
    except FileNotFoundError as exc:
        return {
            'startup': 'failed',
            'interaction': 'unverified_no_browser',
            'checked': 'static-html-asset-check',
            'detail': str(exc),
            'missing': [],
        }
    try:
        html_path = confined_path(base, entry, must_exist=True)
        html_bytes = html_path.read_bytes()
    except Exception as exc:
        return {
            'startup': 'failed',
            'interaction': 'unverified_no_browser',
            'checked': 'static-html-asset-check',
            'entry': entry,
            'detail': f'Entry could not be read safely: {type(exc).__name__}',
            'missing': [],
        }
    parser = _AssetRefParser()
    try:
        parser.feed(html_bytes.decode('utf-8', errors='replace'))
    except Exception:
        pass
    entry_dir = str(Path(entry).parent)
    missing: list[str] = []
    external_refs = 0
    for kind, ref in parser.refs:
        if ref.startswith(('http://', 'https://', '//')):
            external_refs += 1
            continue
        if ref.startswith(('data:', 'blob:', '#', 'mailto:')):
            continue
        clean_ref = ref.split('?')[0].split('#')[0]
        if not clean_ref:
            continue
        try:
            rel = f'{entry_dir}/{clean_ref}' if entry_dir != '.' else clean_ref
            p = confined_path(base, rel)
            if not p.is_file():
                missing.append(clean_ref)
        except Exception:
            missing.append(clean_ref)
    startup = 'pass' if not missing else 'failed'
    return {
        'startup': startup,
        'interaction': 'unverified_no_browser',
        'checked': 'static-html-asset-check',
        'entry': entry,
        'missing': missing[:20],
        'externalRefs': external_refs,
        'note': 'Offline static check of entry and local asset paths. Browser interaction is not claimed without a headless browser run.',
    }


class CoveOrchestrator:
    def __init__(
        self,
        store: CoveWorkspaceStore,
        adapter: FccPrivateAdapter,
        *,
        worker_script: Path | None = None,
        spawn_fn: Callable[..., Any] | None = None,
        cli_runner: Any | None = None,
    ) -> None:
        self.store = store
        self.adapter = adapter
        self.worker_script = Path(worker_script) if worker_script else WORKER_SCRIPT
        self.cli_runner = cli_runner if cli_runner is not None else OfficialCliEngineRunner(provision_root=cove_data_root() / 'cli-provision')
        self._spawn_fn = spawn_fn or asyncio.create_subprocess_exec
        self._jobs: dict[str, JobState] = {}
        self._project_busy: dict[str, str] = {}

    def _live_public(self, owner_id: str, project_id: str) -> dict[str, Any] | None:
        project = self.store.get_project(owner_id, project_id)
        if project is None:
            return None
        active_jid = self._project_busy.get(project_id)
        js = self._jobs.get(active_jid) if active_jid else None
        if js is not None and js.status == 'running':
            project['busy'] = True
            project['live'] = {
                'jobId': js.job_id,
                'text': js.live_text[-12000:],
                'tools': list(js.live_tools[-60:]),
                'engine': js.engine,
                'model': js.model,
            }
        else:
            project['live'] = None
        return project

    async def delete_code_project(self, owner_id: str, project_id: str) -> dict[str, Any]:
        validate_id(project_id, 'project id')
        job_id = self._project_busy.get(project_id)
        job = self._jobs.get(job_id) if job_id else None
        if job is not None and job.owner_id == owner_id and job.status == 'running':
            raise CoveServiceError(409, 'PROJECT_BUSY', 'Stop this build before deleting it.')
        try:
            deleted = self.store.delete_project(owner_id, project_id)
        except RuntimeError as exc:
            raise CoveServiceError(409, 'PROJECT_BUSY', str(exc)) from None
        if not deleted:
            raise CoveServiceError(404, 'PROJECT_NOT_FOUND', 'Project not found.')
        for jid, saved_job in list(self._jobs.items()):
            if saved_job.owner_id == owner_id and saved_job.project_id == project_id:
                self._jobs.pop(jid, None)
        self._project_busy.pop(project_id, None)
        return {'deleted': True, 'id': project_id, 'chats': self.store.list_projects(owner_id, mode='code')}

    async def get_chat_view(self, owner_id: str, project_id: str) -> dict[str, Any] | None:
        return self._live_public(owner_id, project_id)

    def _extract_history(self, owner_id: str, project_id: str, current_prompt: str, uploads: list[str]) -> list[dict[str, str]]:
        project = self.store.get_project(owner_id, project_id) or {}
        history: list[dict[str, str]] = []
        prior = [m for m in (project.get('messages') or []) if not m.get('error')]
        # Drop the just-appended current user message from `prior` tail to rebuild cleanly below.
        if prior and prior[-1].get('role') == 'user' and prior[-1].get('text') == current_prompt:
            prior = prior[:-1]
        for m in prior[-24:]:
            if m.get('role') in ('user', 'assistant') and m.get('text'):
                history.append({'role': m['role'], 'content': str(m['text'])[:24_000]})
        prompt_text = current_prompt
        if uploads:
            refs = ', '.join(uploads)
            prompt_text += f'\n\n[Attached files saved in workspace at: {refs}. Inspect them inside the workspace when needed.]'
        history.append({'role': 'user', 'content': prompt_text})
        return history

    @staticmethod
    def _authorize_diagnostics(user, engine, mode, prompt):
        host_diagnostics = diagnostics_requested(prompt)
        if host_diagnostics:
            if getattr(user, 'role', None) != 'admin' or engine == 'chat' or mode != 'code':
                raise CoveServiceError(403, 'HOST_DIAGNOSTICS_FORBIDDEN', 'MacNAS diagnostics require an authenticated administrator coding job.')
            if engine == 'claude':
                raise CoveServiceError(422, 'CC_CLONE_NO_DIAGNOSTICS', 'cc-clone has no host diagnostics. Choose a supported engine for /macnas.')
            if not diagnostics_permitted():
                raise CoveServiceError(422, 'HOST_DIAGNOSTICS_DISABLED', 'MacNAS diagnostics are not enabled on this host.')

        return host_diagnostics

    async def submit_job(
        self,
        user,
        *,
        engine: str,
        model: str | None = None,
        profile: str | None = None,
        prompt: str,
        project_id: str | None = None,
        uploads: list[dict[str, Any]] | None = None,
        operation_id: str | None = None,
        mode: str | None = None,
        retry_key: str | None = None,
    ) -> dict[str, Any]:
        engine = (engine or '').strip()
        if engine not in COVE_ENGINES:
            raise CoveServiceError(422, 'UNSUPPORTED_ENGINE', f"Engine '{engine}' is not a supported Cove engine.")
        prompt = (prompt or '').strip()
        if not prompt:
            raise CoveServiceError(400, 'EMPTY_PROMPT', 'Write a message or build request first.')
        if len(prompt) > 200_000:
            raise CoveServiceError(422, 'PROMPT_TOO_LARGE', 'Message exceeds the 200,000 character limit.')

        mode = mode or ('chat' if engine == 'chat' else 'code')
        host_diagnostics = self._authorize_diagnostics(user, engine, mode, prompt)
        owned = self.store.get_project(user.id, project_id) if project_id else None
        if host_diagnostics and project_id and (not owned or owned.get('mode') != 'code'):
            raise CoveServiceError(403, 'HOST_DIAGNOSTICS_FORBIDDEN', 'Diagnostics require an owned Code workspace.')

        route_model = normalize_route_model(model, profile)
        if not route_model:
            raise CoveServiceError(422, 'MODEL_REQUIRED', 'Select an explicit free model or free-only combo before sending.')

        job_kind = 'chat' if mode == 'chat' else 'code'

        # Idempotency pre-check BEFORE creating a new project: a retried create call
        # without project_id must map to the original operation's project.
        up_names_hash = sorted(str(u.get('name')) for u in (uploads or []))
        requested_pid = project_id or None
        payload_hash = hashlib.sha256(
            json.dumps(
                {'engine': engine, 'model': route_model, 'prompt': prompt, 'project_id': requested_pid, 'uploads': up_names_hash},
                sort_keys=True,
            ).encode('utf-8')
        ).hexdigest()

        if operation_id:
            operation_id = operation_id.strip()[:128]
            existing_op = self.store.get_operation(operation_id)
            if existing_op is not None:
                if existing_op.get('owner_id') != user.id or existing_op.get('kind') != job_kind:
                    raise CoveServiceError(409, 'OPERATION_CONFLICT', 'Use a fresh operation id.')
                if existing_op.get('hash') != payload_hash:
                    raise CoveServiceError(
                        409,
                        'OPERATION_CONFLICT',
                        'operation_id was already submitted with a different prompt or model. Use a fresh operation id.',
                        {'existingJob': existing_op.get('job_id')},
                    )
                dup_pid = existing_op.get('project_id')
                dup_view = self._live_public(user.id, dup_pid) if dup_pid else None
                return {'chat': dup_view, 'job': existing_op.get('job_id'), 'duplicate': True, 'operation_id': operation_id}

        if mode == 'code' and engine == 'chat':
            raise CoveServiceError(422, 'CODE_ENGINE_REQUIRED', 'Select a coding engine.')
        if engine != 'chat' and not route_model.startswith(('cove:model:', 'cove:combo:')):
            raise CoveServiceError(422, 'FREE_ROUTE_REQUIRED', 'Choose an eligible free Code route.')

        # Validate engine/model pairing via real FCC policy before spawning anything.
        verdict = await self.adapter.validate_route(engine, route_model)
        if not verdict.get('ok'):
            raise CoveServiceError(
                422,
                str(verdict.get('code') or 'ENGINE_MODEL_UNSUPPORTED'),
                str(verdict.get('reason') or 'Engine/model pair rejected by Cove policy.'),
                {'engine': engine, 'model': route_model, 'eligibility': verdict},
            )

        if engine in ('claude', 'codex', 'opencode', 'antigravity'):
            cli_status = self.cli_runner.provisioning_status(engine, verify_runtime=True)
            if not cli_status.get('available'):
                raise CoveServiceError(
                    422,
                    'CLI_ENGINE_NOT_PROVISIONED',
                    str(cli_status.get('reason') or 'Official CLI runtime is not provisioned.'),
                    {
                        'engine': engine,
                        'engineCode': cli_status.get('code'),
                        'missing': cli_status.get('missing') or [],
                        'pinnedVersion': cli_status.get('pinnedVersion'),
                        'checks': cli_status.get('checks') or {},
                        'neverSubstituted': True,
                    },
                )

        # Resolve or create owned project.
        created_new_project = False
        if project_id:
            existing = self.store.get_project(user.id, project_id)
            if existing is None:
                raise CoveServiceError(404, 'PROJECT_NOT_FOUND', 'Project or conversation not found.')
            # Authorization can change while awaiting route validation. Only
            # honor continuing consent if it was on both before and after.
            if host_diagnostics:
                self._authorize_diagnostics(user, engine, mode, prompt)
            elif (owned and owned.get('hostDiagnosticsEnabled') is True
                  and existing.get('hostDiagnosticsEnabled') is True and existing.get('mode') == 'code'
                  and mode == 'code' and engine not in ('chat', 'claude') and getattr(user, 'role', None) == 'admin'
                  and diagnostics_permitted()):
                host_diagnostics = True
            if retry_key and existing.get('retryKey') != retry_key:
                raise CoveServiceError(409, 'RETRY_KEY_MISMATCH', 'This attempt has already been resumed. Reload the project.')
            pid = project_id
        else:
            created_p = self.store.create_project(
                user.id,
                title=prompt[:72],
                mode=mode,
                engine=engine,
                profile=route_model,
            )
            pid = created_p['id']
            created_new_project = True

        # Per-project concurrency lock: never run two jobs on one workspace simultaneously.
        active_jid = self._project_busy.get(pid)
        if active_jid and active_jid in self._jobs and self._jobs[active_jid].status == 'running':
            raise CoveServiceError(
                409,
                'PROJECT_BUSY',
                'A job is already running in this project. Stop it or wait for completion before starting another.',
                {'activeJob': active_jid},
            )

        jid = uuid4().hex
        if operation_id:
            try:
                jid, created = self.store.begin_operation(operation_id, jid, payload_hash, job_kind, pid, user.id)
            except DuplicateOperationError as exc:
                raise CoveServiceError(
                    409,
                    'OPERATION_CONFLICT',
                    'operation_id was already submitted with a different prompt or model. Use a fresh operation id.',
                    {'existingJob': exc.existing_job_id},
                ) from None
            if not created:
                dup_view = self._live_public(user.id, pid)
                return {'chat': dup_view, 'job': jid, 'duplicate': True, 'operation_id': operation_id}
        else:
            self.store.begin_operation(f'auto-{jid}', jid, payload_hash, job_kind, pid, user.id)

        try:
            saved_uploads = self.store.save_uploads(user.id, pid, uploads or [])
        except ValueError as exc:
            if created_new_project and mode == 'code':
                try:
                    self.store.delete_project(user.id, pid)
                except Exception:
                    pass
            raise CoveServiceError(422, 'UPLOAD_REJECTED', str(exc)) from None

        # Save original snapshot before the first build mutates workspace.
        if mode == 'code':
            self.store.save_original_snapshot(user.id, pid)

        if not retry_key:
            self.store.append_message(
                user.id,
                pid,
                {'role': 'user', 'text': prompt, 'uploads': saved_uploads or None, 'engine': engine},
            )

        workspace = self.store.workspace_dir(user.id, pid)
        spec = {
            'job_id': jid,
            'engine': engine,
            'model': route_model,
            'messages': self._extract_history(user.id, pid, prompt, saved_uploads),
            'fcc_base_url': self.adapter.base_url,
            'workspace_dir': str(workspace),
            'cli_prompt': ((AGENT_HINT + '\n\n') if engine != 'chat' and mode == 'code' else '') + self._build_cli_prompt(user.id, pid, prompt, saved_uploads),
            'host_diagnostics': host_diagnostics,
            'max_steps': 14 if engine != 'chat' else 1,
            'timeout_seconds': cove_worker_timeout(),
            'sandbox_timeout': cove_sandbox_timeout(),
        }
        spec_dir = self.store.project_dir(user.id, pid) / 'jobs'
        spec_dir.mkdir(parents=True, exist_ok=True)
        spec_path = spec_dir / f'spec-{jid}.json'
        spec_path.write_text(json.dumps(spec), encoding='utf-8')

        js = JobState(job_id=jid, project_id=pid, owner_id=user.id, engine=engine, model=route_model, kind=job_kind)
        self._jobs[jid] = js
        self._project_busy[pid] = jid
        self.store.update_project(user.id, pid, {'busy': True, 'engine': engine, 'profile': route_model, 'retryKey': None, 'lastJobId': jid})

        try:
            task = asyncio.create_task(self._run_job(js, spec, spec_path))
            if not hasattr(self, '_tasks'):
                self._tasks: dict[str, asyncio.Task] = {}
            self._tasks[jid] = task
        except Exception as exc:
            self._project_busy.pop(pid, None)
            self.store.update_project(user.id, pid, {'busy': False})
            spec_path.unlink(missing_ok=True)
            raise CoveServiceError(500, 'WORKER_SPAWN_FAILED', f'Could not start isolated worker: {type(exc).__name__}') from None

        view = self._live_public(user.id, pid)
        return {'chat': view, 'job': jid, 'duplicate': False, 'operation_id': operation_id, 'eligibility': verdict}

    async def _read_stderr_tail(self, proc: asyncio.subprocess.Process) -> bytes:
        chunks = bytearray()
        try:
            while True:
                data = await proc.stderr.read(4096)  # type: ignore[union-attr]
                if not data:
                    break
                chunks.extend(data)
                if len(chunks) > 65536:
                    chunks = chunks[-65536:]
        except Exception:
            pass
        return bytes(chunks)

    def _build_cli_prompt(self, owner_id: str, pid: str, current_prompt: str, uploads: list[str]) -> str:
        project = self.store.get_project(owner_id, pid) or {}
        prior = [m for m in (project.get('messages') or []) if m.get('role') in ('user', 'assistant') and m.get('text')]
        # On Resume the task is already in history. Keep earlier progress but
        # supply the task only once, as the current instruction.
        if '\n\n[Resume from the current saved workspace checkpoint.' in current_prompt:
            original = current_prompt.split('\n\n[Resume from the current saved workspace checkpoint.', 1)[0]
            prior = [m for m in prior if not (m['role'] == 'user' and
                     m['text'].split('\n\n[Resume from the current saved workspace checkpoint.', 1)[0] == original)]
        if prior and prior[-1].get('role') == 'user' and prior[-1].get('text') == current_prompt:
            prior = prior[:-1]
        ctx_lines = []
        for m in prior[-8:]:
            ctx_lines.append(f"{m['role']}: {str(m['text'])[:2000]}")
        parts = []
        if ctx_lines:
            parts.append('Earlier context in this project (workspace files already hold prior outputs):\n' + '\n'.join(ctx_lines))
        parts.append(current_prompt)
        if uploads:
            parts.append('Uploaded files are saved in the workspace under: ' + ', '.join(uploads))
        return '\n\n'.join(parts)

    async def _execute_cli_engine(self, js: JobState, spec: dict[str, Any]) -> None:
        # AF_UNIX sun_path max is 107 bytes. A private per-job directory avoids long project paths.
        run_root = Path(tempfile.mkdtemp(prefix='cove-cli-', dir='/tmp'))
        handoff_candidates: list[str] = []
        pinned_model = js.model
        if str(js.model).startswith('cove:combo:'):
            # Resolve priority or round-robin once. Every CLI tool turn is pinned to
            # a concrete route until a verified checkpoint handoff starts a new round.
            try:
                plan = await self.adapter.plan_code_route(js.engine, js.model)
                candidates = plan.get('candidates') or []
                if not plan.get('ok') or not candidates or not all(
                    isinstance(m, str) and m.startswith('cove:model:') for m in candidates
                ):
                    raise ValueError('No eligible concrete route')
                pinned_model, *handoff_candidates = list(dict.fromkeys(candidates))
            except Exception:
                js.error = {
                    'code': 'NO_READY_FREE_ROUTE', 'failure_kind': 'eligibility',
                    'message': 'The selected free combo has no usable route plan. No provider request was sent.',
                }
                shutil.rmtree(run_root, ignore_errors=True)
                return
        # A pinned single-model selection stays pinned. Never inject ambient fallback models.

        def save_cp(label: str, extra: dict[str, Any]) -> str:
            cp = self.store.save_checkpoint(js.owner_id, js.project_id, label, extra=extra)
            return cp['summary']['rev']

        def publish(ev: dict[str, Any]) -> None:
            if ev.get('type') == 'delta':
                js.live_text += str(ev.get('text') or '')
            elif ev.get('type') == 'tool':
                tool_id = ev.get('tool_id')
                row = {'name': ev.get('name'), 'detail': ev.get('detail'), 'failed': bool(ev.get('failed')), 'status': ev.get('status'), 'tool_id': tool_id}
                prev = next((x for x in js.live_tools if tool_id and x.get('tool_id') == tool_id), None)
                if prev is not None:
                    for k,v in row.items():
                        if v is not None and v != '' and not (k == 'name' and v == 'tool_result'): prev[k] = v
                else:
                    js.live_tools.append(row)
            js.publish(ev)

        def register_proc(p: Any) -> None:
            js.proc = p

        timeout_s = float(cove_worker_timeout()) * 3 if js.engine != 'chat' else float(cove_worker_timeout())
        try:
            result = await self.cli_runner.run_engine_job(
                engine=js.engine,
                route_model=pinned_model,
                prompt=str(spec.get('cli_prompt') or ''),
                workspace_dir=self.store.workspace_dir(js.owner_id, js.project_id),
                run_root=run_root,
                upstream_base_url=self.adapter.base_url,
                gateway_token=self.adapter.proxy_token,
                validate_route_fn=lambda eng, m: self.adapter.validate_route(eng, m),
                free_handoff_models=handoff_candidates,
                max_handoffs=len(handoff_candidates),
                max_turns=24,
                timeout_seconds=max(120.0, timeout_s),
                save_checkpoint_cb=save_cp,
                publish_cb=publish,
                is_stop_requested=lambda: js.stop_requested,
                register_proc=register_proc,
                **({'host_diagnostics': True} if spec.get('host_diagnostics') is True else {}),
            )
            js.cli_meta = {
                'handoffs': result.get('handoffs') or [],
                'executionMode': (result.get('final') or result.get('error') or {}).get('executionMode'),
            }
            if result.get('ok') and result.get('final') is not None:
                js.final = {**result['final'], 'model_requested': js.model}
                js.stop_requested = False
            elif result.get('stopped') or js.stop_requested:
                js.status = 'stopped'
                js.stop_requested = True
                js.final = None
                js.error = None
            else:
                js.error = result.get('error') or {
                    'message': 'Official CLI execution failed.',
                    'failure_kind': 'model_defect',
                    'code': 'CLI_EXECUTION_FAILED',
                }
        except Exception as exc:
            js.error = {
                'code': 'CLI_RUNNER_INTERNAL',
                'message': f'Official CLI runner encountered an internal error ({type(exc).__name__}).',
                'failure_kind': 'internal',
            }
        finally:
            shutil.rmtree(run_root, ignore_errors=True)

    async def _run_job(self, js: JobState, spec: dict[str, Any], spec_path: Path) -> None:
        workspace = Path(spec['workspace_dir'])
        timeout_s = float(spec.get('timeout_seconds') or 180.0) + 20.0
        try:
            if js.engine in ('claude', 'codex', 'opencode', 'antigravity'):
                await self._execute_cli_engine(js, spec)
                return
            try:
                proc = await self._spawn_fn(
                    sys.executable,
                    '-I',
                    '-B',
                    str(self.worker_script),
                    str(spec_path),
                    cwd=str(workspace),
                    env={**clean_subprocess_env(workspace), 'COVE_FCC_PROXY_TOKEN': self.adapter.proxy_token},
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except Exception as exc:
                js.error = {
                    'message': f'Failed to launch isolated worker subprocess ({type(exc).__name__}).',
                    'failure_kind': 'internal',
                    'code': 'SPAWN_FAILED',
                }
                return

            js.proc = proc
            stderr_task = asyncio.create_task(self._read_stderr_tail(proc))
            deadline = asyncio.get_event_loop().time() + timeout_s

            while True:
                remaining = deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    js.error = {'message': 'Worker exceeded its execution deadline and was stopped.', 'failure_kind': 'transport', 'code': 'WORKER_TIMEOUT'}
                    proc.kill()
                    break
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=min(remaining, 25.0))  # type: ignore[union-attr]
                except asyncio.TimeoutError:
                    if proc.returncode is not None:
                        break
                    continue
                if not line:
                    break
                text = line.decode('utf-8', errors='replace').strip()
                if not text:
                    continue
                try:
                    ev = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                js.publish(ev)
                if ev.get('type') == 'delta':
                    js.live_text += str(ev.get('text') or '')
                elif ev.get('type') == 'tool':
                    js.live_tools.append({'name': ev.get('name'), 'detail': ev.get('detail'), 'failed': bool(ev.get('failed'))})
                elif ev.get('type') == 'done':
                    js.final = ev
                elif ev.get('type') == 'error':
                    js.error = ev

            try:
                rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                proc.kill()
                rc = await proc.wait()
            stderr_tail = await stderr_task

            if js.final is None and js.error is None and not js.stop_requested:
                hint = stderr_tail.decode('utf-8', errors='replace')[-500:].strip()
                js.error = {
                    'message': f'Isolated worker exited with code {rc} before returning a result.' + (f' ({hint})' if hint else ''),
                    'failure_kind': 'internal',
                    'code': 'WORKER_EXIT',
                }
        finally:
            pid = js.project_id
            uid = js.owner_id
            try:
                spec_path.unlink(missing_ok=True)
            except OSError:
                pass

            if self._project_busy.get(pid) == js.job_id:
                self._project_busy.pop(pid, None)

            has_html = any(f['name'].lower().endswith(('.html', '.htm')) for f in self.store.list_files(uid, pid))
            validation = None
            if js.final is not None and not js.stop_requested:
                status = 'completed'
                js.status = status
                cp = self.store.save_checkpoint(uid, pid, 'completed', extra={'engine': js.engine, 'model': js.final.get('served_model') or js.model})
                cp_rev = cp['summary']['rev']
                if js.kind == 'code':
                    validation = static_preview_check(self.store, uid, pid, self.store.workspace_dir(uid, pid))
                code_status = ('saved' if has_html else 'saved_no_html') if cp['summary']['fileCount'] else 'no_files'
                self.store.append_message(uid, pid, {
                    'role': 'assistant',
                    'text': js.final.get('text') or '',
                    'model': js.final.get('served_model'),
                    'modelRequested': js.model,
                    'engine': js.engine,
                    'tools': js.final.get('tools') or js.live_tools or None,
                    'codeStatus': code_status if js.kind == 'code' else None,
                    'validation': validation if js.kind == 'code' else None,
                    'handoffs': js.final.get('handoffs') or None,
                    'executionMode': js.final.get('executionMode'),
                    'cliVersion': js.final.get('cli_version'),
                    'fixture': js.final.get('fixture') if 'fixture' in js.final else None,
                })
                self.store.update_project(uid, pid, {
                    'busy': False,
                    'pendingPreview': False,
                    'handoff': None,
                    'retryKey': None,
                })
            elif js.stop_requested or js.status == 'stopped':
                js.status = 'stopped'
                cp = self.store.save_checkpoint(uid, pid, 'stopped-checkpoint', extra={'engine': js.engine, 'model': js.model})
                cp_rev = cp['summary']['rev']
                msg = (f'Stopped by user. Partial workspace files were preserved in checkpoint {cp_rev}.'
                       if cp['summary']['fileCount'] else 'Stopped by user before any workspace files were saved.')
                self.store.append_message(uid, pid, {
                    'role': 'assistant',
                    'text': msg,
                    'model': None,
                    'modelRequested': js.model,
                    'engine': js.engine,
                    'tools': js.live_tools or None,
                    'codeStatus': 'stopped' if js.kind == 'code' else None,
                    'failureKind': 'stopped',
                })
                self.store.update_project(uid, pid, {
                    'busy': False,
                    'pendingPreview': False,
                    'handoff': {'nonce': uuid4().hex[:12], 'rev': cp_rev, 'reason': 'stopped'} if cp['summary']['fileCount'] else None,
                    'retryKey': uuid4().hex[:16],
                })
            else:
                js.status = 'failed'
                err = js.error or {}
                kind = str(err.get('failure_kind') or 'transport')
                message = str(err.get('message') or 'The selected route did not complete the request.')
                tools = err.get('tools') if isinstance(err.get('tools'), list) else js.live_tools
                cp = self.store.save_checkpoint(uid, pid, f'checkpoint-{kind}', extra={'engine': js.engine, 'model': js.model, 'reason': message[:160]})
                cp_rev = cp['summary']['rev']
                nonce = uuid4().hex[:12]
                self.store.append_message(uid, pid, {
                    'role': 'assistant',
                    'text': err.get('text_so_far') or '',
                    'error': message,
                    'failureKind': kind,
                    'model': None,
                    'modelRequested': js.model,
                    'engine': js.engine,
                    'tools': tools or None,
                    'attemptedModels': err.get('attempted_models') or None,
                    'codeStatus': 'failed' if js.kind == 'code' else None,
                    'handoffs': err.get('handoffs') or None,
                    'executionMode': err.get('executionMode'),
                    'fixture': err.get('fixture') if 'fixture' in err else None,
                })
                self.store.update_project(uid, pid, {
                    'busy': False,
                    'pendingPreview': False,
                    'handoff': {'nonce': nonce, 'rev': cp_rev, 'reason': kind} if cp['summary']['fileCount'] else None,
                    'retryKey': uuid4().hex[:16],
                })

            self.store.update_job_record(js.job_id, {
                'status': js.status,
                'finished_at': utc_now_iso(),
                'checkpoint_rev': cp_rev,
            })
            self._prune_finished_jobs()
            js.publish({'type': 'end', 'status': js.status, 'projectId': pid, 'job': js.job_id})
            for q in list(js.queues):
                try:
                    q.put_nowait(None)
                except asyncio.QueueFull:
                    pass

    def _prune_finished_jobs(self, max_finished: int = 64) -> None:
        finished = [jid for jid, st in self._jobs.items() if st.status != 'running']
        excess = len(finished) - max_finished
        if excess > 0:
            for jid in finished[:excess]:
                self._jobs.pop(jid, None)
                if hasattr(self, '_tasks'):
                    self._tasks.pop(jid, None)

    def get_job_state(self, user_id: str, job_id: str) -> JobState | None:
        js = self._jobs.get(job_id)
        if js is None or js.owner_id != user_id:
            return None
        return js

    async def stop_job(self, user_id: str, *, project_id: str | None = None, job_id: str | None = None) -> dict[str, Any]:
        target: JobState | None = None
        if job_id:
            target = self.get_job_state(user_id, job_id)
        elif project_id:
            jid = self._project_busy.get(project_id)
            if jid:
                target = self.get_job_state(user_id, jid)
            # Verify project ownership even when job is not active.
            if self.store.get_project(user_id, project_id) is None:
                raise CoveServiceError(404, 'PROJECT_NOT_FOUND', 'Project not found.')
        if target is None:
            return {'stopped': False, 'message': 'No active job to stop.'}
        target.stop_requested = True
        proc = target.proc
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass

            async def _force_kill_later():
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass

            asyncio.create_task(_force_kill_later())
        return {'stopped': True, 'job': target.job_id}

    async def retry_job(
        self,
        user,
        project_id: str,
        *,
        engine: str | None = None,
        model: str | None = None,
        profile: str | None = None,
        operation_id: str | None = None,
        resume_from_checkpoint: bool = True,
    ) -> dict[str, Any]:
        project = self.store.get_project(user.id, project_id)
        if project is None:
            raise CoveServiceError(404, 'PROJECT_NOT_FOUND', 'Project not found.')
        if project.get('busy'):
            raise CoveServiceError(409, 'PROJECT_BUSY', 'This project is already running a job.')

        chosen_engine = (engine or project.get('engine') or 'chat').strip()
        # Explicit retry selections take precedence over the previous failed route.
        # The UI sends profile, not model; only reuse the saved route when
        # neither explicit selection was provided.
        chosen_model = normalize_route_model(model, profile) or normalize_route_model(None, project.get('profile'))
        messages = project.get('messages') or []
        last_user = next((m.get('text') for m in reversed(messages) if m.get('role') == 'user'), None) or ''
        if not last_user.strip():
            title = project.get('title') or ''
            last_user = 'Continue the task' if diagnostics_requested(title) else title or 'Continue the task'
        resume_suffix = '\n\n[Resume from the current saved workspace checkpoint. Continue and complete/fix the remaining work; do not wipe unrelated saved files.]'
        # Repeated retries should not append the same instruction indefinitely.
        while last_user.endswith(resume_suffix):
            last_user = last_user[:-len(resume_suffix)]
        prompt = last_user + resume_suffix

        self._authorize_diagnostics(user, chosen_engine, project.get('mode'), prompt)
        revision = (project.get('handoff') or {}).get('rev')
        if resume_from_checkpoint and revision and project.get('mode') == 'code':
            try:
                self.store.recover_missing_files(user.id, project_id, revision)
            except (ValueError, OSError, KeyError, TypeError):
                raise CoveServiceError(409, 'CHECKPOINT_UNAVAILABLE',
                    'The checkpoint could not be verified. No new worker started. Review saved files before retrying.') from None

        return await self.submit_job(
            user,
            engine=chosen_engine,
            model=chosen_model,
            prompt=prompt,
            project_id=project_id,
            operation_id=operation_id,
            mode=project.get('mode'),
            retry_key=project.get('retryKey') if project.get('mode') == 'code' else None,
        )

    async def stream_job(self, user_id: str, job_id: str, timeout_seconds: float = 600.0) -> AsyncIterator[str]:
        js = self.get_job_state(user_id, job_id)
        if js is None:
            raise CoveServiceError(404, 'JOB_NOT_FOUND', 'Job not found.')
        index = 0
        started_at = asyncio.get_event_loop().time()
        last_activity = started_at
        while True:
            while index < len(js.events):
                ev = js.events[index]
                index += 1
                last_activity = asyncio.get_event_loop().time()
                yield f'data: {json.dumps(ev, ensure_ascii=False)}\n\n'
                if ev.get('type') == 'end':
                    return
            if js.status != 'running':
                yield f'data: {json.dumps({"type": "end", "status": js.status, "job": job_id}, ensure_ascii=False)}\n\n'
                return
            now = asyncio.get_event_loop().time()
            if now - last_activity > 15.0:
                last_activity = now
                yield ': keepalive\n\n'
            if timeout_seconds and (now - started_at) > timeout_seconds:
                yield f'data: {json.dumps({"type": "end", "status": "timeout", "job": job_id}, ensure_ascii=False)}\n\n'
                return
            await asyncio.sleep(0.25)
