"""Opt-in, bounded MacNAS diagnostics for isolated Cove coding jobs.

The host executes only the literal read-only argv below, as its existing
unprivileged service account, before each authorized CLI round. Results are
a timestamped snapshot, not an interactive shell or a network bridge.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone

PREFIX = "/macnas"
ENABLE_ENV = "COVE_ENABLE_HOST_DIAGNOSTICS"
SNAPSHOT_PATH = "/run/cove-macnas.json"
HELPER_PATH = "/run/cove-macnas.py"
MAX_OUTPUT = 24_000

# No user/model argument, path, URL, environment, or shell interpolation.
COMMANDS = {
    "system": (("/usr/bin/hostname",), ("/usr/bin/uname", "-srmo")),
    "uptime": (("/usr/bin/uptime",),),
    "cpu": (("/usr/bin/cat", "/proc/loadavg"), ("/usr/bin/cat", "/proc/stat")),
    "memory": (("/usr/bin/free", "-b"),),
    "disk": (("/usr/bin/df", "-P", "-B1", "-l"),
             ("/usr/bin/df", "-P", "-B1", "/", "/tmp", "/var/log")),
    "network": (("/usr/bin/cat", "/proc/net/dev"),),
    "temperature": (("/usr/bin/sensors", "-j"),),
    "cove-health": (
        ("/usr/bin/curl", "--noproxy", "*", "--connect-timeout", "2", "--max-time", "3",
         "-sS", "-o", "/dev/null", "-w", "%{http_code}", "http://127.0.0.1:4274/health"),
        ("/usr/bin/curl", "--noproxy", "*", "--connect-timeout", "2", "--max-time", "3",
         "-sS", "-o", "/dev/null", "-w", "%{http_code}", "http://127.0.0.1:4275/health"),
    ),
}
SAFE_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C", "HOME": "/nonexistent"}


def requested(prompt: str) -> bool:
    # Match only the initial user-authored token; never history or model output.
    return bool(prompt.split(maxsplit=1) and prompt.split(maxsplit=1)[0] == PREFIX)


def enabled() -> bool:
    return sys.platform.startswith("linux") and os.environ.get(ENABLE_ENV) == "1"


def _capture(argv: tuple[str, ...]) -> dict:
    try:
        r = subprocess.run(argv, cwd="/", env=SAFE_ENV, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=4, check=False, shell=False)
        return {"argv": list(argv), "exit_code": r.returncode,
                "output": r.stdout[:MAX_OUTPUT].decode("utf-8", errors="replace"),
                "truncated": len(r.stdout) > MAX_OUTPUT,
                "status": "reported" if r.returncode == 0 else "unavailable"}
    except (OSError, subprocess.TimeoutExpired):
        return {"argv": list(argv), "status": "unavailable", "output": ""}


def collect() -> dict:
    if not enabled() or not hasattr(os, "geteuid") or os.geteuid() == 0:
        return {"status": "unavailable", "reason": "Host diagnostics are disabled or not running unprivileged."}
    started = datetime.now(timezone.utc).isoformat()
    results = {name: [_capture(argv) for argv in commands] for name, commands in COMMANDS.items()}
    return {"status": "reported", "source": "MacNAS host (outside job sandbox)",
            "started_at": started, "completed_at": datetime.now(timezone.utc).isoformat(),
            "commands": results}


HELPER_SOURCE = r'''import json
import sys
from pathlib import Path

snapshot = json.loads(Path("/run/cove-macnas.json").read_text(encoding="utf-8"))
commands = snapshot.get("commands", {})
args = sys.argv[1:]
if len(args) != 1 or args[0] not in ({"all", "list"} | set(commands)):
    print("Usage: python3 /run/cove-macnas.py list|all|<listed command>", file=sys.stderr)
    sys.exit(2)
if args[0] == "all":
    result = snapshot
elif args[0] == "list":
    result = {"status": snapshot.get("status"), "commands": sorted(commands)}
else:
    result = {"source": snapshot.get("source"), "started_at": snapshot.get("started_at"),
              "completed_at": snapshot.get("completed_at"), "command": args[0],
              "results": commands[args[0]]}
print(json.dumps(result, indent=2, ensure_ascii=False))
'''


def prepare_bindings(round_dir: Path) -> list[tuple[str, str]]:
    """Write only inside the private host-owned round dir, never the staged workspace."""
    snapshot = round_dir / "macnas-diagnostics.json"
    helper = round_dir / "macnas-diagnostics.py"
    for path, data in ((snapshot, json.dumps(collect(), ensure_ascii=False)), (helper, HELPER_SOURCE)):
        # Exclusive creation and explicit read-only mode; caller owns the private dir.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
    return [(str(snapshot), SNAPSHOT_PATH), (str(helper), HELPER_PATH)]


PROMPT_INSTRUCTIONS = (
    "[Cove trusted host diagnostics, explicitly enabled by the administrator for this job] "
    "Run python3 /run/cove-macnas.py list, then python3 /run/cove-macnas.py <name> "
    "(or all). These are real fixed read-only MacNAS host command results collected at "
    "the start of this round, with timestamps and unavailable states; they are not live "
    "per-invocation shell commands. Do not claim they are current after the snapshot. "
    "Use them only for the requested task. Builds and arbitrary commands remain isolated "
    "inside /workspace. No SSH, LAN, root, host writes, arbitrary host commands, or service changes."
)
