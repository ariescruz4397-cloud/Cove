"""Pure-stdlib path confinement helpers shared by store, sandbox and worker.

Safe for import inside the isolated worker subprocess (no Open WebUI imports).
"""

from __future__ import annotations

import os
import re
from pathlib import Path

SAFE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')

# Hidden/internal directories that are never exposed as workspace artifacts.
BLOCKED_PARTS = {'.cove', '.git', '__pycache__', '.cove-sandbox', 'node_modules'}


def validate_id(value: str, label: str = 'id') -> str:
    cleaned = (value or '').strip()
    if not SAFE_ID_RE.fullmatch(cleaned):
        raise ValueError(f'Invalid {label}: only 1-64 letters, digits, "-" or "_" are allowed.')
    return cleaned


def clean_relative_path(rel: str, *, allow_blocked: bool = False) -> str:
    """Normalize a relative POSIX-like path and reject traversal/drive escapes."""
    if rel is None:
        raise ValueError('Path is required.')
    text = str(rel).replace('\\', '/').strip()
    if '\x00' in text or not text:
        raise ValueError('Invalid empty or NUL-containing path.')
    if text.startswith('/') or re.match(r'^[A-Za-z]:', text):
        raise ValueError('Absolute or drive-qualified paths are not allowed.')
    parts = [p for p in text.split('/') if p not in ('', '.')]
    if not parts:
        raise ValueError('Path must name a file.')
    for part in parts:
        if part == '..' or ':' in part:
            raise ValueError(f'Unsafe path segment in "{rel}".')
        if not allow_blocked and (part in BLOCKED_PARTS or part.startswith('.env')):
            raise ValueError(f'Restricted internal path segment "{part}" is not accessible.')
    return '/'.join(parts)


def confined_path(root: Path, rel: str, *, allow_blocked: bool = False, must_exist: bool = False) -> Path:
    """Resolve ``rel`` inside ``root`` with symlink and traversal rejection."""
    root_real = Path(root).resolve()
    rel_clean = clean_relative_path(rel, allow_blocked=allow_blocked)
    candidate = root_real.joinpath(*rel_clean.split('/'))

    # Walk existing ancestors: refuse symbolic links (even ones pointing inside).
    cursor = root_real
    rel_parts = rel_clean.split('/')
    for index, part in enumerate(rel_parts):
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError('Symbolic links are not allowed in workspace paths.')
        # Only walk existing ancestors; remaining components do not exist yet.
        if not cursor.exists() and index < len(rel_parts) - 1:
            break

    resolved = Path(os.path.abspath(candidate))
    real_resolved = resolved.resolve()
    try:
        real_resolved.relative_to(root_real)
    except ValueError:
        raise ValueError('Path escapes the confined workspace root.') from None

    if must_exist and not real_resolved.is_file():
        raise FileNotFoundError(f'Workspace file not found: {rel_clean}')
    return real_resolved


# Extensions safe to serve in sandboxed /deploy HTML previews.
PREVIEW_EXTENSIONS = {
    '.html': 'text/html; charset=utf-8',
    '.htm': 'text/html; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.js': 'application/javascript; charset=utf-8',
    '.mjs': 'application/javascript; charset=utf-8',
    '.json': 'application/json; charset=utf-8',
    '.svg': 'image/svg+xml',
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.gif': 'image/gif',
    '.webp': 'image/webp',
    '.ico': 'image/x-icon',
    '.woff': 'font/woff',
    '.woff2': 'font/woff2',
    '.txt': 'text/plain; charset=utf-8',
    '.map': 'application/json; charset=utf-8',
}
