"""Genuine Linux OS sandbox (bubblewrap namespaces) for official Claude Code / Codex CLIs.

Pure standard library. Provides:
- ``probe_bwrap_sandbox()``: verifies unprivileged bwrap user+network namespaces, loopback
  bring-up via CAP_NET_ADMIN and capability drop to CapEff=0 + NoNewPrivs=1 actually work.
- Staged workspace isolation: host project workspace is never bind-mounted directly.
  Files are copied into a per-job staging directory excluding secrets (.env*), project
  hooks/MCP settings (.claude, .codex, .mcp.json), VCS metadata and symlinks. Only that
  staging directory is mounted read-write at /workspace inside bwrap. Outputs are copied
  back through path-confinement checks after the sandbox process exits.
- Bubblewrap network namespace isolation (--unshare-net): ZERO external TCP/IP interfaces
  or routes. Inside the sandbox a tiny raw TCP<->AF_UNIX loopback relay bridges only to
  the single bind-mounted per-job Unix socket (/run/cove-gateway.sock) served by the host
  ScopedGatewayBroker. The sandbox therefore has no route to the internet, LAN, NAS or
  host loopback services.
- Read-only root filesystem (/usr read-only, tmpfs /etc with synthetic passwd/group and
  tmpfs /tmp), official CLI directory mounted read-only at /opt/cove-cli, non-root UID
  (host unprivileged UID mapped inside user namespace), CapEff=0, NoNewPrivs=1 and
  CPU/AS/FSIZE/NOFILE/NPROC rlimits applied before exec'ing the untrusted CLI.
"""

from __future__ import annotations

from pathlib import Path
import os
import shutil
import subprocess
import time
from typing import Any

try:  # package import inside Open WebUI
    from .paths import clean_relative_path, confined_path
    from .cli_spec import CLI_BLOCKED_PARTS, CLI_BLOCKED_PREFIXES
except ImportError:  # standalone test import with module directory on sys.path
    from paths import clean_relative_path, confined_path  # type: ignore
    from cli_spec import CLI_BLOCKED_PARTS, CLI_BLOCKED_PREFIXES  # type: ignore

MAX_STAGE_FILES = 10_000
MAX_STAGE_BYTES = 200 * 1024 * 1024
MAX_SINGLE_FILE_BYTES = 64 * 1024 * 1024

_PROBE_CACHE: dict[str, Any] | None = None

# Runs INSIDE bwrap. Stdlib only. Reads /run/cove-task.json and spawns official CLI argv.
SANDBOX_INIT_SOURCE = r'''
import collections
import ctypes
import fcntl
import json
import os
import resource
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

SPEC_PATH = "/run/cove-task.json"
GW_UNIX_PATH = "/run/cove-gateway.sock"
RELAY_TOKEN_PLACEHOLDER = "__COVE_RELAY_PORT__"


def bring_loopback_up():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        ifreq = fcntl.ioctl(s.fileno(), 0x8913, struct.pack("16sH", b"lo", 0))
        flags = struct.unpack("16sH", ifreq)[1] | 1  # IFF_UP
        fcntl.ioctl(s.fileno(), 0x8914, struct.pack("16sH", b"lo", flags))
    finally:
        s.close()


def mount_private_devpts():
    os.mkdir("/dev/pts", 0o755)
    libc = ctypes.CDLL(None, use_errno=True)
    # New private instance; no host PTYs or host /dev mounted. nosuid + noexec.
    rc = libc.mount(b"devpts", b"/dev/pts", b"devpts", 2 | 8, b"newinstance,ptmxmode=0666,mode=0620")
    if rc != 0:
        raise RuntimeError("Private devpts mount failed: " + str(ctypes.get_errno()))
    os.symlink("/dev/pts/ptmx", "/dev/ptmx")


def drop_all_caps_and_no_new_privs():
    libc = ctypes.CDLL(None, use_errno=True)
    PR_CAPBSET_DROP = 24
    PR_SET_NO_NEW_PRIVS = 38
    for cap in range(0, 41):
        libc.prctl(PR_CAPBSET_DROP, cap, 0, 0, 0)

    class CapHeader(ctypes.Structure):
        _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]

    class CapData(ctypes.Structure):
        _fields_ = [
            ("effective", ctypes.c_uint32),
            ("permitted", ctypes.c_uint32),
            ("inheritable", ctypes.c_uint32),
        ]

    hdr = CapHeader(0x20080522, 0)
    arr = (CapData * 2)()
    if hasattr(libc, "capset"):
        libc.capset(ctypes.byref(hdr), ctypes.byref(arr))
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise RuntimeError("Failed to set PR_SET_NO_NEW_PRIVS")


def read_capeff():
    for line in open("/proc/self/status", encoding="utf-8"):
        if line.startswith("CapEff:"):
            return line.split()[1].strip()
    return "unknown"


def pipe_pair(tcp_conn, unix_conn):
    try:
        sockets = [tcp_conn, unix_conn]
        idle_deadline = time.monotonic() + 300.0
        open_read = {tcp_conn: True, unix_conn: True}
        while time.monotonic() < idle_deadline:
            active = [s for s in sockets if open_read[s]]
            if not active:
                break
            rlist, _, _ = select.select(active, [], [], 5.0)
            if not rlist:
                continue
            idle_deadline = time.monotonic() + 300.0
            for src in rlist:
                dst = unix_conn if src is tcp_conn else tcp_conn
                other = unix_conn if dst is tcp_conn else tcp_conn
                try:
                    data = src.recv(65536)
                except OSError:
                    data = b""
                if not data:
                    open_read[src] = False
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    continue
                try:
                    dst.sendall(data)
                except OSError:
                    open_read[dst] = False
                    try:
                        other.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
    finally:
        for s in (tcp_conn, unix_conn):
            try:
                s.close()
            except OSError:
                pass


def start_relay():
    ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ls.bind(("127.0.0.1", 0))
    ls.listen(32)
    ls.settimeout(0.5)
    port = ls.getsockname()[1]
    state = {"stop": False}

    def accept_loop():
        while not state["stop"]:
            try:
                tcp_c, _ = ls.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                u = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                u.settimeout(10.0)
                u.connect(GW_UNIX_PATH)
                u.settimeout(None)
            except OSError:
                tcp_c.close()
                continue
            t = threading.Thread(target=pipe_pair, args=(tcp_c, u), daemon=True)
            t.start()

    th = threading.Thread(target=accept_loop, daemon=True)
    th.start()
    return ls, state, port


def set_child_limits(timeout_seconds):
    cpu = max(5, int(timeout_seconds) + 10)
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 5))
        resource.setrlimit(resource.RLIMIT_AS, (6 * 1024 * 1024 * 1024, 6 * 1024 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024 * 1024, 64 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (1024, 1024))
        resource.setrlimit(resource.RLIMIT_NPROC, (512, 512))
    except Exception:
        pass


def main():
    with open(SPEC_PATH, encoding="utf-8") as f:
        spec = json.load(f)
    timeout_s = float(spec.get("timeout_seconds") or 180.0)

    bring_loopback_up()
    mount_private_devpts()
    drop_all_caps_and_no_new_privs()
    capeff = read_capeff()
    status = dict(line.split(":",1) for line in open("/proc/self/status") if ":" in line)
    if capeff not in ("0000000000000000", "0") or any(int(status[k].strip(),16) != 0 for k in ("CapPrm", "CapInh", "CapAmb")) or status["NoNewPrivs"].strip() != "1":
        sys.stderr.write("COVE_SANDBOX_REFUSED: capabilities could not be dropped (CapEff=" + capeff + ")\n")
        sys.exit(90)

    if spec.get("engine") == "codex":
        # Codex nests bwrap inside the worker. It requires these paths even
        # for non-interactive commands. Never import host devices. This is
        # bounded per-job scratch, not POSIX character device emulation.
        with open("/dev/null", "xb"):
            pass
        with open("/dev/zero", "xb") as zeros:
            zeros.truncate(1024 * 1024)
        os.chmod("/dev/zero", 0o400)
        for path in ("/dev/full", "/dev/tty"):
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0))

        def feed_entropy(fd):
            while True:
                os.write(fd, os.urandom(4096))

        for path in ("/dev/random", "/dev/urandom"):
            os.mkfifo(path, 0o600)
            fd = os.open(path, os.O_RDWR)
            os.chmod(path, 0o400)
            threading.Thread(target=feed_entropy, args=(fd,), daemon=True).start()

    ls, state, port = start_relay()
    port_s = str(port)

    def subst(val):
        if isinstance(val, str):
            return val.replace(RELAY_TOKEN_PLACEHOLDER, port_s)
        return val

    argv = [subst(a) for a in spec["argv"]]
    child_env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": "/tmp/home",
        "TMPDIR": "/tmp",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "USER": "cove",
        "LOGNAME": "cove",
    }
    for k, v in (spec.get("env_extra") or {}).items():
        child_env[str(k)] = str(subst(str(v)))

    if spec.get("engine") == "opencode":
        cfg = child_env.pop("COVE_OPENCODE_CONFIG")
        config_dir = "/tmp/home/.config/opencode"
        os.makedirs(config_dir, mode=0o700, exist_ok=True)
        with open(config_dir + "/opencode.json", "w", encoding="utf-8") as f:
            f.write(cfg)
        os.chmod(config_dir + "/opencode.json", 0o600)
    proc = subprocess.Popen(
        argv,
        cwd=spec.get("workdir") or "/workspace",
        env=child_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        preexec_fn=lambda: set_child_limits(timeout_s),
    )
    try:
        proc.stdin.close()
    except Exception:
        pass

    err_tail = collections.deque(maxlen=4096)

    def drain_out():
        try:
            while True:
                data = proc.stdout.read(65536)
                if not data:
                    break
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
        except Exception:
            pass

    def drain_err():
        try:
            while True:
                data = proc.stderr.read(4096)
                if not data:
                    break
                err_tail.append(data)
        except Exception:
            pass

    t_out = threading.Thread(target=drain_out, daemon=True)
    t_err = threading.Thread(target=drain_err, daemon=True)
    t_out.start()
    t_err.start()

    def on_signal(signum, frame):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    deadline = time.monotonic() + timeout_s
    timed_out = False
    while True:
        rc = proc.poll()
        if rc is not None:
            break
        if time.monotonic() > deadline:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            break
        time.sleep(0.1)

    try:
        rc = proc.wait(timeout=5)
    except Exception:
        proc.kill()
        rc = proc.wait()

    t_out.join(timeout=3)
    t_err.join(timeout=2)
    state["stop"] = True
    try:
        ls.close()
    except Exception:
        pass

    tail = b"".join(err_tail).decode("utf-8", errors="replace")[-32000:]
    if tail:
        sys.stderr.write(tail)
        sys.stderr.flush()
    if timed_out:
        sys.stderr.write("\nCOVE_SANDBOX_TIMEOUT: CLI exceeded sandbox wall-clock limit.\n")
        sys.exit(124)
    sys.exit(int(rc) if rc is not None else 1)


if __name__ == "__main__":
    main()
'''


def probe_bwrap_sandbox(force: bool = False) -> dict[str, Any]:
    """Verify real Linux bwrap OS sandbox can isolate netns and drop to CapEff=0."""
    global _PROBE_CACHE
    if _PROBE_CACHE is not None and not force:
        return _PROBE_CACHE

    result: dict[str, Any] = {
        "backend": "bwrap" if os.name == "posix" else "none",
        "available": False,
        "reason": "",
        "features": {
            "user_namespace": False,
            "network_namespace_isolated": False,
            "private_loopback": False,
            "cap_drop_zero": False,
            "no_new_privs": False,
            "read_only_rootfs": False,
        },
    }
    if not sys_platform_linux():
        result["reason"] = "Linux bwrap namespace sandbox requires a Linux host. Host kernel is not Linux."
        _PROBE_CACHE = result
        return result
    bwrap_bin = shutil.which("bwrap")
    if not bwrap_bin:
        result["reason"] = "bubblewrap ('bwrap') binary not found on PATH. Install bubblewrap to enable the Linux OS sandbox."
        _PROBE_CACHE = result
        return result

    # Reuse the real drop-cap helper from SANDBOX_INIT_SOURCE for exact verification.
    drop_part = SANDBOX_INIT_SOURCE[
        SANDBOX_INIT_SOURCE.index("def drop_all_caps_and_no_new_privs"):
        SANDBOX_INIT_SOURCE.index("def read_capeff")
    ]
    full_check = (
        "import fcntl,socket,struct,ctypes\n"
        "s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)\n"
        "f=struct.unpack('16sH',fcntl.ioctl(s.fileno(),0x8913,struct.pack('16sH',b'lo',0)))[1]|1\n"
        "fcntl.ioctl(s.fileno(),0x8914,struct.pack('16sH',b'lo',f))\n"
        + SANDBOX_INIT_SOURCE[SANDBOX_INIT_SOURCE.index("def mount_private_devpts"):SANDBOX_INIT_SOURCE.index("def drop_all_caps_and_no_new_privs")]
        + "\nimport os; mount_private_devpts()\n"
        + drop_part
        + "\ndrop_all_caps_and_no_new_privs()\n"
        "c=[l.split()[1].strip() for l in open('/proc/self/status') if l.startswith('CapEff:')][0]\n"
        "n=[l.split()[1] for l in open('/proc/self/status') if l.startswith('NoNewPrivs:')][0]\n"
        "print('CAPEFF='+c+' NNP='+n)\n"
        "try:\n"
        " w=open('/usr/cove_probe_write','w'); w.close(); print('USR_RO=NO')\n"
        "except OSError:\n"
        " print('USR_RO=YES')\n"
        "srv=socket.socket(); srv.bind(('127.0.0.1',0)); srv.listen(1); srv.close()\n"
        "print('LOOPBACK_BIND_OK')\n"
        "import pty,os; a,b=pty.openpty(); os.close(a); os.close(b); print('PRIVATE_PTY_OK')\n"
        "try:\n"
        " c=socket.create_connection(('1.1.1.1',53),timeout=1); print('EXTNET=OPEN')\n"
        "except OSError:\n"
        " print('EXTNET=BLOCKED')\n"
    )
    argv = [
        bwrap_bin,
        "--unshare-user", "--unshare-net", "--unshare-ipc", "--unshare-pid", "--unshare-uts", "--unshare-cgroup",
        "--cap-add", "CAP_NET_ADMIN", "--cap-add", "CAP_SYS_ADMIN",
        "--die-with-parent", "--new-session",
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64",
        "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/dev",
        "--clearenv", "--setenv", "PATH", "/usr/bin:/bin",
        "/usr/bin/python3", "-c", full_check,
    ]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    except Exception as exc:
        result["reason"] = f"bwrap probe failed to execute ({type(exc).__name__}: {exc})."
        _PROBE_CACHE = result
        return result

    out = r.stdout or ""
    ok_ro = "USR_RO=YES" in out
    ok_net = "EXTNET=BLOCKED" in out
    ok_cap = "CAPEFF=0000000000000000" in out
    ok_nnp = "NNP=1" in out
    ok_lo = "LOOPBACK_BIND_OK" in out
    ok_pty = "PRIVATE_PTY_OK" in out
    result["features"].update({
        "user_namespace": ok_cap,
        "network_namespace_isolated": ok_net,
        "private_loopback": ok_lo,
        "cap_drop_zero": ok_cap,
        "no_new_privs": ok_nnp,
        "read_only_rootfs": ok_ro,
    })
    result["available"] = r.returncode == 0 and ok_ro and ok_net and ok_cap and ok_nnp and ok_lo and ok_pty
    if result["available"]:
        result["reason"] = "bubblewrap user+network namespaces, read-only /usr, private loopback, CapEff=0 and NoNewPrivs=1 verified."
    else:
        detail = (r.stderr or out).strip()[:240]
        result["reason"] = f"bwrap probe returned code {r.returncode} without all isolation guarantees. {detail}"
    _PROBE_CACHE = result
    return result


def sys_platform_linux() -> bool:
    import sys
    return sys.platform.startswith("linux")


def _is_blocked_rel(rel_posix: str) -> bool:
    parts = rel_posix.replace("\\", "/").split("/")
    for part in parts:
        if part in CLI_BLOCKED_PARTS or any(part.lower().startswith(p) for p in CLI_BLOCKED_PREFIXES):
            return True
    return False


def stage_workspace_files(src_workspace: Path, stage_dir: Path) -> dict[str, Any]:
    """Copy project workspace into isolated per-job staging dir (no secrets/hooks/symlinks)."""
    src = Path(src_workspace).resolve()
    dst = Path(stage_dir).resolve()
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)
    staged: set[str] = set()
    total_bytes = 0
    skipped = 0
    if not src.is_dir():
        return {"files": [], "stagedSet": staged, "skipped": 0, "totalBytes": 0}

    for p in sorted(src.rglob("*")):
        if p.is_symlink():
            skipped += 1
            continue
        if not p.is_file():
            continue
        try:
            rel = p.relative_to(src).as_posix()
            clean = clean_relative_path(rel, allow_blocked=True)
        except ValueError:
            skipped += 1
            continue
        if _is_blocked_rel(clean):
            skipped += 1
            continue
        size = p.stat().st_size
        if size > MAX_SINGLE_FILE_BYTES or len(staged) >= MAX_STAGE_FILES or (total_bytes + size) > MAX_STAGE_BYTES:
            skipped += 1
            continue
        target = dst.joinpath(*clean.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, target)
        staged.add(clean)
        total_bytes += size

    return {"files": sorted(staged), "stagedSet": staged, "skipped": skipped, "totalBytes": total_bytes}


def collect_workspace_files(stage_dir: Path, dst_workspace: Path, staged_initial: set[str]) -> dict[str, Any]:
    """Copy allowed sandbox outputs back into project workspace with confinement checks.

    Refuses symlinks, .env*, hooks/MCP config directories, and files outside dst root.
    Only files that existed in ``staged_initial`` and were deleted inside sandbox are removed.
    """
    src = Path(stage_dir).resolve()
    dst_root = Path(dst_workspace).resolve()
    dst_root.mkdir(parents=True, exist_ok=True)
    present: set[str] = set()
    copied = 0
    skipped = 0
    total_bytes = 0

    if src.is_dir():
        for p in sorted(src.rglob("*")):
            if p.is_symlink() or not p.is_file():
                if p.is_symlink():
                    skipped += 1
                continue
            try:
                rel = clean_relative_path(p.relative_to(src).as_posix(), allow_blocked=True)
            except ValueError:
                skipped += 1
                continue
            if _is_blocked_rel(rel):
                skipped += 1
                continue
            size = p.stat().st_size
            if size > MAX_SINGLE_FILE_BYTES:
                skipped += 1
                continue
            data = p.read_bytes()
            # Confined target verification (also walks parent components for symlinks).
            target = confined_path(dst_root, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            # Re-check after mkdir to prevent symlink swap between check and write.
            target = confined_path(dst_root, rel)
            tmp_target = target.with_name(f".cove-write-{os.getpid()}-{abs(hash(rel)) & 0xffff:x}.tmp")
            tmp_target.write_bytes(data)
            os.replace(tmp_target, target)
            present.add(rel)
            copied += 1
            total_bytes += len(data)

    removed = 0
    # A skipped, unsafe or oversized replacement is not a confirmed deletion.
    for rel in sorted(staged_initial - present) if not skipped else ():
        try:
            if _is_blocked_rel(rel):
                continue
            target = confined_path(dst_root, rel, must_exist=False)
            if target.is_file() and not target.is_symlink():
                target.unlink()
                removed += 1
        except (ValueError, OSError):
            continue

    return {"copied": copied, "removed": removed, "skipped": skipped, "bytes": total_bytes}


def system_root_mounts() -> list[str]:
    """Read-only /usr plus /bin, /lib, /lib64 compatibility symlinks/mounts (merged-usr safe)."""
    args = ["--ro-bind", "/usr", "/usr"]
    for d in ("/bin", "/lib", "/lib64"):
        if os.path.islink(d):
            target = os.readlink(d)
            args += ["--symlink", target, d]
        elif os.path.isdir(d) and d not in ("/usr",):
            args += ["--ro-bind", d, d]
    return args


def build_bwrap_argv(
    *,
    stage_dir: str | Path,
    spec_path: str | Path,
    cli_dir: str | Path,
    unix_sock_path: str | Path,
    run_dir: str | Path,
    extra_ro_binds: list[tuple[str, str]] | None = None,
) -> list[str]:
    """Build exact bwrap argv for running the in-sandbox bootstrap."""
    bwrap_bin = shutil.which("bwrap") or "bwrap"
    run_dir_p = Path(run_dir)
    etc_dir = run_dir_p / "etc-minimal"
    etc_dir.mkdir(parents=True, exist_ok=True)
    uid = os.getuid() if hasattr(os, "getuid") else 65534
    gid = os.getgid() if hasattr(os, "getgid") else 65534
    (etc_dir / "passwd").write_text(f"cove:x:{uid}:{gid}:Cove Sandbox:/tmp/home:/usr/sbin/nologin\n", encoding="utf-8")
    (etc_dir / "group").write_text(f"cove:x:{gid}:\n", encoding="utf-8")
    (etc_dir / "resolv.conf").write_text("# Networking disabled in Cove CLI sandbox\n", encoding="utf-8")

    argv: list[str] = [
        bwrap_bin,
        "--unshare-user", "--unshare-net", "--unshare-ipc", "--unshare-pid", "--unshare-uts", "--unshare-cgroup",
        "--cap-add", "CAP_NET_ADMIN", "--cap-add", "CAP_SYS_ADMIN",
        "--die-with-parent", "--new-session",
        *system_root_mounts(),
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--size", "2097152", "--tmpfs", "/dev",
    ]
    argv += [
        "--tmpfs", "/etc",
        "--ro-bind", str(etc_dir / "passwd"), "/etc/passwd",
        "--ro-bind", str(etc_dir / "group"), "/etc/group",
        "--ro-bind", str(etc_dir / "resolv.conf"), "/etc/resolv.conf",
        "--dir", "/tmp/home",
        "--tmpfs", "/var/lib/cove-cli-home",
        "--ro-bind", str(cli_dir), "/opt/cove-cli",
        "--bind", str(stage_dir), "/workspace",
        "--ro-bind", str(spec_path), "/run/cove-task.json",
        "--bind", str(unix_sock_path), "/run/cove-gateway.sock",
    ]
    for host_path, sandbox_path in (extra_ro_binds or []):
        argv += ["--ro-bind", str(host_path), str(sandbox_path)]

    argv += [
        "--chdir", "/workspace",
        "--clearenv",
        "--setenv", "PATH", "/usr/bin:/bin",
        "--setenv", "HOME", "/tmp/home",
        "--setenv", "TMPDIR", "/tmp",
        "--setenv", "LANG", "C.UTF-8",
        "--setenv", "TERM", "dumb",
        "/usr/bin/python3", "-c", SANDBOX_INIT_SOURCE,
    ]
    return argv
