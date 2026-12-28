"""Environment configuration and path helpers for the Open WebUI Cove adapter."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit

from open_webui.env import DATA_DIR

COVE_ENGINES = ('chat', 'claude', 'codex', 'opencode', 'antigravity')
ENGINE_LABELS = {
    'chat': 'Ordinary Chat',
    'claude': 'Claude Code (cc-clone)',
    'codex': 'Codex',
    'opencode': 'OpenCode',
    'antigravity': 'Antigravity',
}

DEFAULT_FCC_BASE_URL = 'http://127.0.0.1:8082'


def is_loopback_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in {'http', 'https'}:
        return False
    host = (parts.hostname or '').strip('[]').lower()
    return host in {'localhost', '127.0.0.1', '::1'}


def cove_fcc_base_url() -> str:
    raw = os.environ.get('COVE_FCC_BASE_URL', '').strip() or DEFAULT_FCC_BASE_URL
    return raw.rstrip('/')


def cove_fcc_proxy_token() -> str:
    # Proxy/gateway token used by FCC require_proxy_auth when proxy auth is enabled.
    return os.environ.get('COVE_FCC_PROXY_TOKEN', '').strip() or os.environ.get(
        'COVE_ANTHROPIC_AUTH_TOKEN', ''
    ).strip() or os.environ.get('ANTHROPIC_AUTH_TOKEN', '').strip()


def cove_admin_token() -> str:
    return os.environ.get('COVE_ADMIN_TOKEN', '').strip()


def cove_data_root() -> Path:
    override = os.environ.get('COVE_DATA_DIR', '').strip()
    root = Path(override).resolve() if override else (DATA_DIR / 'cove').resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def cove_worker_timeout() -> float:
    try:
        return max(15.0, min(900.0, float(os.environ.get('COVE_WORKER_TIMEOUT', '180'))))
    except ValueError:
        return 180.0


def cove_sandbox_timeout() -> float:
    try:
        return max(2.0, min(60.0, float(os.environ.get('COVE_SANDBOX_TIMEOUT', '10'))))
    except ValueError:
        return 10.0
