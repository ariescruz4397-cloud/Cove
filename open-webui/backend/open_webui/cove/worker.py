"""Ordinary Chat streaming worker subprocess (FCC /cove/v1/chat/completions only).

Claude Code and Codex engines are NEVER run here. They execute exclusively via
``OfficialCliEngineRunner`` using the official CLI binaries inside a genuine OS
sandbox (see cli_runner.py / cli_sandbox.py). Custom HTTP tool loops have been removed.
The FCC proxy token is read from COVE_FCC_PROXY_TOKEN env, not stored in spec files.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx  # noqa: E402

logging.disable(logging.CRITICAL)


def emit(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + '\n')
    sys.stdout.flush()


def redact_local(text: str, secrets: list[str]) -> str:
    out = text or ''
    for s in secrets:
        if s and len(s) >= 4:
            out = out.replace(s, '[REDACTED]')
    return out[:2000]


def classify_http(status: int, body_text: str) -> tuple[str, str]:
    low = body_text.lower()
    if status == 429 or 'rate limit' in low or 'quota' in low:
        return 'quota', 'quota_or_rate_limit'
    if status in (401, 403):
        return 'auth', 'provider_auth'
    if status in (400, 404, 422):
        if 'model' in low or 'engine' in low or 'free' in low:
            return 'eligibility', 'engine_model_or_route'
        return 'model_defect', 'invalid_request'
    if status in (502, 503, 504) or status >= 500:
        return 'transport', 'upstream_or_transport'
    return 'transport', f'http_{status}'


def text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get('text') or item.get('content')
                if isinstance(t, str):
                    parts.append(t)
        return '\n'.join(p for p in parts if p)
    return ''


def _sse_json_iter(response: httpx.Response):
    for raw_line in response.iter_lines():
        line = raw_line.strip()
        if not line or not line.startswith('data:'):
            continue
        data = line[5:].strip()
        if data == '[DONE]':
            return
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        if isinstance(obj, dict):
            yield obj


def run_chat(client: httpx.Client, spec: dict[str, Any], secrets: list[str]) -> int:
    started = time.monotonic()
    body = {
        'model': spec['model'],
        'stream': True,
        'messages': spec.get('messages') or [],
    }
    if spec.get('max_tokens'):
        body['max_tokens'] = int(spec['max_tokens'])
    headers = {'X-Cove-Engine': 'chat', 'Accept': 'text/event-stream'}
    emit({'type': 'meta', 'engine': 'chat', 'model_requested': spec['model'], 'implementation': 'fcc-chat-completions-worker'})
    full_parts: list[str] = []
    served_model = None
    try:
        with client.stream('POST', '/cove/v1/chat/completions', json=body, headers=headers) as resp:
            if resp.status_code >= 400:
                raw = resp.read().decode('utf-8', errors='replace')
                kind, fcode = classify_http(resp.status_code, raw)
                emit({
                    'type': 'error',
                    'code': fcode,
                    'http_status': resp.status_code,
                    'failure_kind': kind,
                    'message': redact_local(raw[:900], secrets),
                    'engine': 'chat',
                })
                return 2
            served_model = resp.headers.get('x-cove-served-model')
            for chunk in _sse_json_iter(resp):
                if isinstance(chunk.get('error'), dict):
                    msg = str(chunk['error'].get('message') or 'Upstream error')
                    kind = 'quota' if ('rate' in msg.lower() or 'quota' in msg.lower()) else 'model_defect'
                    emit({'type': 'error', 'code': 'STREAM_ERROR', 'message': redact_local(msg, secrets), 'failure_kind': kind, 'engine': 'chat'})
                    return 2
                cm = chunk.get('model')
                if cm and not served_model:
                    served_model = str(cm)
                for choice in chunk.get('choices') or []:
                    delta = choice.get('delta') or {}
                    piece = delta.get('content')
                    if isinstance(piece, str) and piece:
                        full_parts.append(piece)
                        emit({'type': 'delta', 'text': piece})
    except httpx.TimeoutException:
        emit({'type': 'error', 'code': 'UPSTREAM_TIMEOUT', 'message': 'Chat request timed out waiting for the free route.', 'failure_kind': 'transport', 'engine': 'chat'})
        return 2
    except httpx.HTTPError as exc:
        emit({'type': 'error', 'code': 'UPSTREAM_TRANSPORT', 'message': redact_local(f'{type(exc).__name__}: {exc}', secrets), 'failure_kind': 'transport', 'engine': 'chat'})
        return 2

    final_text = ''.join(full_parts).strip()
    emit({
        'type': 'done',
        'text': final_text or '(Model returned an empty response.)',
        'engine': 'chat',
        'served_model': served_model or spec['model'],
        'tools': [],
        'duration_ms': round((time.monotonic() - started) * 1000, 1),
        'engineImpl': 'fcc-chat-completions-worker',
    })
    return 0


def main() -> int:
    if len(sys.argv) != 2:
        emit({'type': 'error', 'code': 'BAD_ARGS', 'message': 'Worker expects one spec JSON file path.', 'failure_kind': 'internal'})
        return 64
    spec_path = Path(sys.argv[1]).resolve()
    try:
        spec = json.loads(spec_path.read_text(encoding='utf-8'))
    except Exception as exc:
        emit({'type': 'error', 'code': 'BAD_SPEC', 'message': f'Could not read worker spec: {type(exc).__name__}', 'failure_kind': 'internal'})
        return 65

    proxy_token = str(spec.get('fcc_proxy_token') or '') or os.environ.get('COVE_FCC_PROXY_TOKEN', '').strip()
    secrets = [proxy_token] if proxy_token else []
    base_url = str(spec.get('fcc_base_url') or '').rstrip('/')
    engine = str(spec.get('engine') or 'chat')
    workspace = Path(spec['workspace_dir']).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    timeout_s = float(spec.get('timeout_seconds') or 180.0)

    if engine in ('claude', 'codex', 'opencode', 'antigravity'):
        emit({
            'type': 'error',
            'code': 'CUSTOM_LOOP_RETIRED',
            'message': 'Claude Code and Codex run only via OfficialCliEngineRunner (official CLIs inside an OS sandbox). Custom tool loops are retired.',
            'failure_kind': 'eligibility',
        })
        return 64
    if engine != 'chat':
        emit({'type': 'error', 'code': 'UNSUPPORTED_ENGINE', 'message': f'Unknown engine {engine}.', 'failure_kind': 'eligibility'})
        return 64

    with httpx.Client(
        base_url=base_url,
        headers={'Authorization': f'Bearer {proxy_token}'},
        timeout=httpx.Timeout(timeout_s, connect=10.0),
        trust_env=False,
    ) as client:
        try:
            return run_chat(client, spec, secrets)
        except Exception as exc:
            emit({'type': 'error', 'code': 'WORKER_INTERNAL', 'message': redact_local(f'{type(exc).__name__}: {exc}', secrets), 'failure_kind': 'internal'})
            return 70


if __name__ == '__main__':
    raise SystemExit(main())
