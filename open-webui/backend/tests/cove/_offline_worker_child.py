"""Offline test worker child used by Open WebUI Cove subprocess supervisor tests.

Runs in a REAL isolated OS subprocess spawned by ``CoveOrchestrator`` but never
opens a socket: it simulates a deterministic local build/stop/failure script
controlled by prompt keywords in the spec file.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time


def emit(obj):
    sys.stdout.write(json.dumps(obj) + '\n')
    sys.stdout.flush()


def main() -> int:
    spec = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    ws = Path(spec['workspace_dir']).resolve()
    engine = spec['engine']
    model = spec['model']
    prompt = spec['messages'][-1]['content'] if spec.get('messages') else ''
    text = prompt if isinstance(prompt, str) else json.dumps(prompt)

    emit({'type': 'meta', 'engine': engine, 'model_requested': model})

    if text.startswith('FAILPAID'):
        emit({
            'type': 'error',
            'code': 'MODEL_NOT_FREE',
            'failure_kind': 'eligibility',
            'message': 'Selected model is not verified free.',
            'engine': engine,
        })
        return 2

    if text.startswith('FAILQUOTA'):
        (ws / 'partial.txt').write_text('partial work before quota limit', encoding='utf-8')
        emit({'type': 'delta', 'text': 'Partial progress before rate limit.'})
        emit({'type': 'tool', 'name': 'write_file', 'detail': 'partial.txt', 'failed': False, 'ok': True})
        emit({
            'type': 'error',
            'code': 'quota_or_rate_limit',
            'http_status': 429,
            'failure_kind': 'quota',
            'message': 'Free route returned 429 rate limit.',
            'engine': engine,
            'served_model': model,
        })
        return 2

    # Write real workspace files for builds.
    if engine != 'chat':
        (ws / 'dist' / 'assets').mkdir(parents=True, exist_ok=True)
        (ws / 'dist' / 'index.html').write_text(
            '<!doctype html><html><head><link rel="stylesheet" href="./style.css"></head>'
            '<body><h1 id="title">Built offline</h1><script src="./assets/app.js"></script></body></html>',
            encoding='utf-8',
        )
        (ws / 'dist' / 'style.css').write_text('h1 { color: #3d4bd8; }', encoding='utf-8')
        (ws / 'dist' / 'assets' / 'app.js').write_text('window.__BUILT = true;', encoding='utf-8')
        emit({'type': 'tool', 'name': 'write_file', 'detail': 'dist/index.html', 'failed': False, 'ok': True})
        time.sleep(0.15)

    if 'SLOWJOB' in text and '[Resume from the current saved workspace checkpoint.' not in text:
        for i in range(200):
            emit({'type': 'delta', 'text': f'tick-{i} '})
            time.sleep(0.1)
        return 0

    # Append-only marker file count tracks how many real worker runs happened.
    counter_file = ws / 'run-count.txt'
    prev = int(counter_file.read_text(encoding='utf-8')) if counter_file.exists() else 0
    counter_file.write_text(str(prev + 1), encoding='utf-8')

    reply = f'SERVED {model} via {engine} run={prev + 1}'
    emit({'type': 'delta', 'text': reply})
    emit({
        'type': 'done',
        'text': reply,
        'engine': engine,
        'served_model': model,
        'tools': [{'name': 'write_file', 'detail': 'dist/index.html', 'failed': False}],
    })
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
