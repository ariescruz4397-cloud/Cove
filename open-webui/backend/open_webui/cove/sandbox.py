"""Environment sanitization for isolated child processes.

Untrusted model code is NEVER executed here. Official Claude Code and Codex CLIs
execute inside the genuine Linux bubblewrap OS sandbox in ``cli_sandbox.py`` with
network namespace isolation, capability drop and staged workspace confinement.
Ordinary Chat streaming uses ``worker.py`` with this minimal non-secret environment.
"""

from __future__ import annotations

import os
from pathlib import Path


def clean_subprocess_env(workspace: Path) -> dict[str, str]:
    """Return a minimal non-secret environment for isolated child processes."""
    keep = ('SystemRoot', 'WINDIR', 'COMSPEC', 'PATH', 'NUMBER_OF_PROCESSORS', 'PATHEXT', 'LANG')
    env = {k: os.environ[k] for k in keep if k in os.environ}
    tmp = str(workspace)
    env['TEMP'] = tmp
    env['TMP'] = tmp
    env['TMPDIR'] = tmp
    env['HOME'] = tmp
    env['USERPROFILE'] = tmp
    env['PYTHONIOENCODING'] = 'utf-8'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env
