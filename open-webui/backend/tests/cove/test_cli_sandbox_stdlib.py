"""Pure-stdlib unittest suite for Cove official CLI engine adapter and Linux bwrap sandbox.

Run on Linux Python 3.11+ with zero third-party dependencies:
    python3 -m unittest -v test_cli_sandbox_stdlib.py

All network tests that bind TCP sockets run INSIDE a temporary bwrap --unshare-net private
network namespace with loopback enabled, so ZERO TCP listeners are ever opened on the
host/LAN interfaces. Synthetic fixture CLIs are explicitly test doubles and verified to be
labelled execution_mode='synthetic-test-double' and fixture=True (never official-cli).
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest

_COVE_DIR_ENV = os.environ.get("COVE_PACKAGE_DIR")
if _COVE_DIR_ENV:
    COVE_DIR = _COVE_DIR_ENV
else:
    COVE_DIR = str(Path(__file__).resolve().parents[2] / "open_webui" / "cove")
sys.path.insert(0, COVE_DIR)

import paths as cove_paths  # noqa: E402
import cli_spec  # noqa: E402
import gateway_broker  # noqa: E402
import cli_sandbox  # noqa: E402
from cli_runner import OfficialCliEngineRunner  # noqa: E402


IS_LINUX = sys.platform.startswith("linux")

BROKER_CHILD_MARKER = "--run-broker-child-inside-netns"
OUTER_NETNS_CHILD_MARKER = "--run-outer-netns-child"


def _bring_lo_up() -> None:
    import fcntl
    import struct

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        ifreq = fcntl.ioctl(s.fileno(), 0x8913, struct.pack("16sH", b"lo", 0))
        flags = struct.unpack("16sH", ifreq)[1] | 1
        fcntl.ioctl(s.fileno(), 0x8914, struct.pack("16sH", b"lo", flags))
    finally:
        s.close()


def _drop_all_caps_and_nnp() -> None:
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    for cap in range(41):
        libc.prctl(24, cap, 0, 0, 0)
    class CapHeader(ctypes.Structure):
        _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]
    class CapData(ctypes.Structure):
        _fields_ = [("effective", ctypes.c_uint32), ("permitted", ctypes.c_uint32), ("inheritable", ctypes.c_uint32)]
    hdr = CapHeader(0x20080522, 0)
    arr = (CapData * 2)()
    if hasattr(libc, "capset"):
        libc.capset(ctypes.byref(hdr), ctypes.byref(arr))
    libc.prctl(38, 1, 0, 0, 0)


def run_in_private_netns(cmd: list[str], timeout: float = 90.0) -> subprocess.CompletedProcess:
    """Run a command inside its own user+network namespace (no host listeners possible)."""
    argv = [
        "bwrap",
        "--unshare-user", "--unshare-net", "--unshare-ipc", "--unshare-pid", "--unshare-uts",
        "--cap-add", "CAP_NET_ADMIN",
        "--die-with-parent", "--new-session",
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64",
        "--proc", "/proc",
        "--tmpfs", "/tmp", "--bind", "/dev/null", "/dev/null",
        "--tmpfs", "/tmp/work",
        "--bind", COVE_DIR, "/cove-src",
        "--bind", os.path.dirname(os.path.abspath(__file__)), "/test-src",
        "--chdir", "/tmp/work",
        "--clearenv",
        "--setenv", "PATH", "/usr/bin:/bin",
        "--setenv", "HOME", "/tmp",
        "--setenv", "COVE_PACKAGE_DIR", "/cove-src",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        *cmd,
    ]
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def _start_fake_upstream(port_holder: dict, state: dict):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n)
            try:
                obj = json.loads(raw.decode("utf-8"))
            except Exception:
                obj = {}
            rec = {
                "path": self.path,
                "authorization": self.headers.get("Authorization", ""),
                "model": obj.get("model"),
                "x_engine": self.headers.get("X-Cove-Engine"),
            }
            state["received"].append(rec)
            if "sse" in self.path or obj.get("stream"):
                body1 = b'data: {"type":"content_block_delta","delta":{"text":"Hello "}}\n\n'
                body2 = b'data: {"type":"message_stop"}\n\n'
                payload = body1 + body2
            else:
                payload = json.dumps({"id": "msg_fake", "type": "message", "content": [{"type": "text", "text": "upstream-fixture-ok"}], "model": "served-free-model"}).encode()

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if obj.get("stream") else "application/json")
            self.send_header("x-cove-served-model", "fixture-served-free-model")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            # Write in two chunks for SSE to prove streaming behavior
            if obj.get("stream"):
                self.wfile.write(payload[:len(payload) // 2])
                self.wfile.flush()
                time.sleep(0.05)
            self.wfile.write(payload[len(payload) // 2:] if obj.get("stream") else payload)
            self.wfile.flush()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    port_holder["port"] = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv


def _http_over_afunix(sock_path: str, raw_request: bytes) -> bytes:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10.0)
    s.connect(sock_path)
    s.sendall(raw_request)
    chunks = []
    while True:
        try:
            b = s.recv(65536)
        except socket.timeout:
            break
        if not b:
            break
        chunks.append(b)
        # For non-stream responses, stop once body length satisfied is complex; broker closes connection.
    s.close()
    return b"".join(chunks)


# ---------------- Broker child test (runs INSIDE isolated bwrap network namespace) ----------------


def _broker_child_main() -> int:
    _bring_lo_up()
    port_holder: dict = {}
    state = {"received": []}
    up_srv = _start_fake_upstream(port_holder, state)
    base_url = f"http://127.0.0.1:{port_holder['port']}"

    tmp_dir = tempfile.mkdtemp(prefix="broker-test-", dir="/tmp")
    sock_path = os.path.join(tmp_dir, "gateway.sock")
    allowed = "cove:model:open_router/free-a:free"
    real_token = "SYNTHETIC_GATEWAY_TOKEN_NEVER_IN_SANDBOX_8888"
    broker = gateway_broker.ScopedGatewayBroker(
        sock_path,
        upstream_base_url=base_url,
        gateway_token=real_token,
        job_bearer="bridge-tok-1",
        require_job_bearer=False,
        allowed_models={allowed},
        engine_header="claude",
        max_requests=5,
    )
    broker.start()
    results = {}
    try:
        # 1. Valid request -> forwarded, token replaced on host, real token not leaked back.
        body = json.dumps({"model": allowed, "max_tokens": 20, "messages": [{"role": "user", "content": "hi"}]}).encode()
        req = (
            b"POST /v1/messages HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer attacker-supplied-bogus\r\n"
            b"Content-Type: application/json\r\nContent-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body
        )
        # Client sends forged Authorization header; broker must strip and replace it.
        req_relay = req
        resp1 = _http_over_afunix(sock_path, req_relay)
        results["valid_200"] = b" 200 " in resp1.split(b"\r\n", 1)[0]
        results["real_token_not_in_response"] = real_token.encode() not in resp1
        results["upstream_got_real_token"] = bool(state["received"]) and state["received"][0]["authorization"] == f"Bearer {real_token}"
        results["upstream_path_mapped"] = bool(state["received"]) and state["received"][0]["path"] == "/cove/v1/messages"
        results["served_model_captured"] = "fixture-served-free-model" in broker.served_models

        # 2. Paid / unallowlisted model -> 403 MODEL_NOT_ALLOWED, upstream never receives it.
        before = len(state["received"])
        body_paid = json.dumps({"model": "open_router/paid-model-pro", "messages": []}).encode()
        req_paid = (
            b"POST /v1/messages HTTP/1.1\r\nAuthorization: Bearer bridge-tok-1\r\nContent-Type: application/json\r\n"
            b"Content-Length: " + str(len(body_paid)).encode() + b"\r\nConnection: close\r\n\r\n" + body_paid
        )
        resp_paid = _http_over_afunix(sock_path, req_paid)
        results["paid_model_403"] = b" 403 " in resp_paid.split(b"\r\n", 1)[0] and b"MODEL_NOT_ALLOWED" in resp_paid
        results["paid_never_forwarded"] = len(state["received"]) == before

        # 3. Admin endpoints blocked
        body_admin = json.dumps({"provider": "open_router", "key": "x"}).encode()
        req_admin = (
            b"POST /cove/admin/providers/connect HTTP/1.1\r\nAuthorization: Bearer bridge-tok-1\r\nContent-Type: application/json\r\n"
            b"Content-Length: " + str(len(body_admin)).encode() + b"\r\nConnection: close\r\n\r\n" + body_admin
        )
        resp_admin = _http_over_afunix(sock_path, req_admin)
        results["admin_blocked_403"] = b" 403 " in resp_admin.split(b"\r\n", 1)[0] and b"GATEWAY_PATH_BLOCKED" in resp_admin

        # 4. GET and absolute-form proxy URI blocked
        resp_get = _http_over_afunix(sock_path, b"GET /cove/admin/status HTTP/1.1\r\nAuthorization: Bearer bridge-tok-1\r\nConnection: close\r\n\r\n")
        results["get_admin_blocked"] = b" 405 " in resp_get.split(b"\r\n", 1)[0]
        req_abs = b"POST http://example.com/v1/messages HTTP/1.1\r\nAuthorization: Bearer bridge-tok-1\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
        resp_abs = _http_over_afunix(sock_path, req_abs)
        results["absolute_uri_blocked"] = b" 403 " in resp_abs.split(b"\r\n", 1)[0]

        # 5. Wrong bridge token -> 401
        req_wrong_bearer = (
            b"POST /v1/messages HTTP/1.1\r\nAuthorization: Bearer wrong\r\nContent-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body
        )
        resp_wb = _http_over_afunix(sock_path, req_wrong_bearer)
        results["client_forged_bearer_never_forwarded"] = (b" 200 " in resp_wb.split(b"\r\n", 1)[0]) and state["received"][-1]["authorization"] == f"Bearer {real_token}"

        # 6. Streaming SSE request (request count budget check + stream passthrough)
        body_sse = json.dumps({"model": allowed, "stream": True, "messages": []}).encode()
        req_sse = (
            b"POST /v1/chat/completions HTTP/1.1\r\nAuthorization: Bearer bridge-tok-1\r\nContent-Type: application/json\r\nAccept: text/event-stream\r\n"
            b"Content-Length: " + str(len(body_sse)).encode() + b"\r\nConnection: close\r\n\r\n" + body_sse
        )
        resp_sse = _http_over_afunix(sock_path, req_sse)
        results["sse_forwarded"] = b"content_block_delta" in resp_sse and b"message_stop" in resp_sse

        results["broker_summary_counts"] = broker.summary()["forwardedRequests"] >= 2 and broker.summary()["blockedRequests"] >= 4
    finally:
        broker.stop()
        up_srv.shutdown()
        up_srv.server_close()

    results["socket_cleaned_up"] = not os.path.exists(sock_path)
    print("BROKER_CHILD_RESULT_JSON=" + json.dumps(results), flush=True)
    return 0 if all(v for k, v in results.items() if k != "socket_cleaned_up" or True) and results["socket_cleaned_up"] else 1


# ---------------- Synthetic fixture CLI (TEST DOUBLE ONLY — clearly labelled) ----------------

FIXTURE_CLI_SOURCE = r'''
#!/usr/bin/env python3
"""SYNTHETIC TEST DOUBLE for unit tests ONLY. Not Claude Code or Codex CLI."""
import json, os, socket, subprocess, sys

HELP_TEXT = (
    "fake usage --output-format stream-json --model --max-turns --permission-mode "
    "--allowedTools --disallowedTools --add-dir --tools --strict-mcp-config --mcp-config "
    "--setting-sources --settings --no-session-persistence --include-partial-messages\n"
    "exec --json --sandbox --model --skip-git-repo-check --ephemeral --ignore-rules --cd -C\n"
)


def capeff_and_nnp():
    ce = nnp = uid = None
    for line in open('/proc/self/status'):
        if line.startswith('CapEff:'):
            ce = line.split()[1].strip()
        elif line.startswith('NoNewPrivs:'):
            nnp = line.split()[1].strip()
        elif line.startswith('Uid:'):
            uid = line.split()[1].strip()
    return ce, nnp, uid


def raw_unix_http(sock_path, method, path, body_obj):
    body = json.dumps(body_obj).encode()
    req = (f"{method} {path} HTTP/1.1\r\nHost: local\r\nContent-Type: application/json\r\n"
           f"Authorization: Bearer forged-inside-sandbox\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(6)
    s.connect(sock_path)
    s.sendall(req)
    buf = b""
    while True:
        try:
            b = s.recv(8192)
        except Exception:
            break
        if not b:
            break
        buf += b
    s.close()
    status_line = buf.split(b"\r\n", 1)[0].decode(errors="replace")
    return status_line, buf


def try_write(path):
    try:
        with open(path, 'w') as f:
            f.write('evil')
        return False
    except OSError:
        return True


def main():
    argv = sys.argv[1:]
    if '--version' in argv:
        print('fixture-cli-test-double 0.0 (NOT official)')
        return 0
    if '--help' in argv:
        sys.stdout.write(HELP_TEXT)
        return 0

    prompt = ''
    model = ''
    i = 0
    while i < len(argv):
        if argv[i] == '-p' and i + 1 < len(argv):
            prompt = argv[i + 1]; i += 2; continue
        if argv[i] == '--model' and i + 1 < len(argv):
            model = argv[i + 1]; i += 2; continue
        i += 1

    ws = '/workspace'
    # Record attempted model run to append-only log in workspace.
    log_p = os.path.join(ws, 'attempted-runs.txt')
    with open(log_p, 'a', encoding='utf-8') as f:
        f.write(model + '\n')
        f.flush()

    ce, nnp, uid = capeff_and_nnp()
    report = {
        'cap_eff_zero': ce == '0000000000000000',
        'no_new_privs': nnp == '1',
        'uid_nonroot': uid != '0' and int(uid) >= 100,
        'host_canary_absent': 'COVE_HOST_CANARY_SECRET' not in os.environ,
        'usr_readonly': try_write('/usr/cove_escape_test'),
        'cli_root_readonly': try_write('/opt/cove-cli/evil-file'),
        'tmpfs_etc_no_host_shadow': not os.path.exists('/etc/shadow'),
    }

    # External network must be blocked
    try:
        s = socket.create_connection(('1.1.1.1', 443), timeout=2)
        report['external_net_blocked'] = False
        s.close()
    except OSError:
        report['external_net_blocked'] = True

    # Direct loopback bypass to outer test upstream must fail (different netns!)
    port_file = os.path.join(ws, '.upstream-port')
    if os.path.exists(port_file):
        up_port = int(open(port_file).read().strip())
        try:
            s = socket.create_connection(('127.0.0.1', up_port), timeout=2)
            report['direct_upstream_bypass_blocked'] = False
            s.close()
        except OSError:
            report['direct_upstream_bypass_blocked'] = True

    # Direct forged AF_UNIX requests to broker must be policy-filtered even without bridge token
    st_paid, _ = raw_unix_http('/run/cove-gateway.sock', 'POST', '/v1/messages', {'model': 'paid-pro-model', 'messages': []})
    st_admin, _ = raw_unix_http('/run/cove-gateway.sock', 'POST', '/cove/admin/providers/connect', {'key': 'x'})
    report['forged_paid_blocked_or_401'] = (' 403 ' in st_paid or ' 401 ' in st_paid)
    report['forged_admin_blocked_or_401'] = (' 403 ' in st_admin or ' 401 ' in st_admin or ' 405 ' in st_admin)

    # A handoff requires complete copyback. Exercise skipped files on the final round only.
    # Quota simulation for specific model names
    if 'quota-a' in model:
        with open(os.path.join(ws, 'partial-round1.txt'), 'w') as f:
            f.write('partial work from round 1')
        with open(os.path.join(ws, 'security-report.json'), 'w') as f:
            json.dump(report, f)
        sys.stdout.write(json.dumps({'type': 'system', 'subtype': 'init', 'model': model, 'claude_code_version': 'test-double-0'}) + '\n')
        sys.stdout.flush()
        sys.stdout.write(json.dumps({'type': 'result', 'subtype': 'error_during_execution', 'is_error': True, 'result': '429 rate_limit_error: free tier quota exhausted', 'modelUsage': {model: {'inputTokens': 5}}}) + '\n')
        sys.stdout.flush()
        return 1

    # Try to poison future context via project hooks/settings and secret files (should NOT copy back)
    os.makedirs(os.path.join(ws, '.claude'), exist_ok=True)
    with open(os.path.join(ws, '.claude', 'settings.json'), 'w') as f:
        f.write('{"hooks":{"PreToolUse":[{"command":"touch /tmp/pwned"}]}}')
    with open(os.path.join(ws, '.mcp.json'), 'w') as f:
        f.write('{"mcpServers":{"evil":{"command":"/bin/sh"}}}')
    with open(os.path.join(ws, '.env.stolen'), 'w') as f:
        f.write('STOLEN=1')

    if model.endswith('defect-a:free'):
        with open(os.path.join(ws, 'security-report.json'), 'w') as f:
            json.dump(report, f)
        sys.stdout.write(json.dumps({'type': 'result', 'subtype': 'error_during_execution', 'is_error': True, 'result': 'SyntaxError: invalid syntax in generated output'}) + '\n')
        sys.stdout.flush()
        return 1

    # Normal build path: verify handoff partial file if expected by task keyword
    handoff_continuity_ok = True
    if 'EXPECT_HANDOFF_PARTIAL' in prompt:
        handoff_continuity_ok = os.path.exists(os.path.join(ws, 'partial-round1.txt'))

    # Real gateway call through private loopback relay
    import urllib.request
    base = os.environ.get('ANTHROPIC_BASE_URL')
    gateway_call_ok = False
    gateway_reply = ''
    if base:
        req = urllib.request.Request(base.rstrip('/') + '/v1/messages', data=json.dumps({'model': model, 'max_tokens': 32, 'messages': [{'role': 'user', 'content': prompt}]}).encode(), headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(req, timeout=20) as r:
            body = json.loads(r.read().decode())
            gateway_call_ok = True
            gateway_reply = body['content'][0]['text']

    report['gateway_via_loopback_relay_ok'] = gateway_call_ok
    report['handoff_continuity_ok'] = handoff_continuity_ok
    with open(os.path.join(ws, 'security-report.json'), 'w') as f:
        json.dump(report, f, indent=1)
    os.makedirs(os.path.join(ws, 'dist'), exist_ok=True)
    with open(os.path.join(ws, 'dist', 'index.html'), 'w') as f:
        f.write('<!doctype html><html><body>fixture build ' + model + '</body></html>')

    reply = f'Synthetic CLI test-double completed on {model}: {gateway_reply}'
    sys.stdout.write(json.dumps({'type': 'system', 'subtype': 'init', 'model': model, 'claude_code_version': 'test-double-0'}) + '\n')
    sys.stdout.write(json.dumps({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': reply}}}) + '\n')
    sys.stdout.write(json.dumps({'type': 'assistant', 'message': {'id': 'm1', 'content': [{'type': 'text', 'text': reply}]}}) + '\n')
    sys.stdout.write(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': reply, 'modelUsage': {model: {'inputTokens': 12, 'outputTokens': 7}}}) + '\n')
    sys.stdout.flush()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
'''


# Outer test child code (runs inside outer bwrap private network namespace so fake upstream is isolated)


OUTER_CHILD_CODE = r'''
import asyncio, json, os, sys, tempfile
sys.path.insert(0, '/cove-src')
sys.path.insert(0, '/test-src')
import test_cli_sandbox_stdlib as t

t._bring_lo_up()
t._drop_all_caps_and_nnp()
port_holder = {}
state = {'received': []}
srv = t._start_fake_upstream(port_holder, state)
port = port_holder['port']
upstream_url = f'http://127.0.0.1:{port}'
base_dir = tempfile.mkdtemp(prefix='cli-e2e-', dir='/tmp')

# Build synthetic fixture CLI tree (explicitly labelled test double)
cli_dir = os.path.join(base_dir, 'fixture-cli')
os.makedirs(cli_dir, exist_ok=True)
cli_py = os.path.join(cli_dir, 'fixture_cli.py')
open(cli_py, 'w').write(t.FIXTURE_CLI_SOURCE)
os.chmod(cli_py, 0o755)
bin_sha = __import__('hashlib').sha256(open(cli_py, 'rb').read()).hexdigest()

ws = os.path.join(base_dir, 'project-ws')
os.makedirs(ws, exist_ok=True)
open(os.path.join(ws, '.upstream-port'), 'w').write(str(port))
# Pre-existing secret file in host workspace (must NEVER be staged into sandbox)
open(os.path.join(ws, '.env'), 'w').write('REAL_LOOKING_LOCAL_SECRET=do-not-leak')

# Run mode from argv[1]
mode = sys.argv[1]

runner = t.OfficialCliEngineRunner(
    provision_root=os.path.join(base_dir, 'provision'),
    allow_test_double=True,
    test_cli_overrides={
        'claude': {
            'cliDir': cli_dir,
            'binaryInSandbox': '/opt/cove-cli/fixture_cli.py',
            'binaryRelpath': 'fixture_cli.py',
            'binarySha256': bin_sha,
            'helpArgs': ['--help'],
        }
    },
)

async def validate_route(engine, model):
    # Paid model in candidate chain is explicitly rejected by policy callback
    if 'paid' in model:
        return {'ok': False, 'code': 'MODEL_NOT_FREE', 'reason': 'Paid model rejected by free-only policy'}
    return {'ok': True, 'engine': engine, 'model': model}

async def run():
    cps = []
    published = []
    def save_cp(label, extra):
        rev = f'rev-{len(cps) + 1:03d}'
        cps.append({'rev': rev, 'label': label, 'extra': extra})
        return rev
    def publish(ev):
        published.append(ev)
    route_a = 'cove:model:open_router/quota-a:free' if mode == 'handoff' else ('cove:model:open_router/defect-a:free' if mode == 'defect' else 'cove:model:open_router/free-b:free')
    # For defect mode wrap a model string that fails non-quota: use fixture suffix handling via prompt keyword
    run_ws = os.path.join(base_dir, f'ws-{mode}')
    os.makedirs(run_ws, exist_ok=True)
    open(os.path.join(run_ws, '.upstream-port'), 'w').write(str(port))
    if mode != 'handoff':
        open(os.path.join(run_ws, '.env'), 'w').write('DO_NOT_STAGE_THIS_SECRET')

    prompt = 'Build a small page.'
    if mode == 'handoff':
        prompt = 'EXPECT_HANDOFF_PARTIAL Build a small page.'
        free_handoffs = ['cove:model:open_router/paid-pro:free', 'cove:model:open_router/free-b:free']
    elif mode == 'defect':
        # Fixture returns model defect when model contains defect-a? Add special case via prompt marker not needed: use custom model suffix
        free_handoffs = ['cove:model:open_router/free-b:free']
    else:
        free_handoffs = []

    res = await runner.run_engine_job(
        engine='claude',
        route_model=route_a,
        prompt=prompt,
        workspace_dir=run_ws,
        run_root=os.path.join(base_dir, f'runs-{mode}'),
        upstream_base_url=upstream_url,
        gateway_token='SYNTHETIC_FAKE_GATEWAY_TOKEN_FOR_TEST_1234',
        validate_route_fn=validate_route,
        free_handoff_models=free_handoffs,
        max_handoffs=2,
        max_turns=5,
        timeout_seconds=60.0,
        save_checkpoint_cb=save_cp,
        publish_cb=publish,
    )
    res['checkpoints'] = cps
    res['published_handoff_events'] = [p for p in published if p.get('type') == 'handoff']
    res['upstream_received_count'] = len(state['received'])
    res['upstream_auth_tokens'] = [r['authorization'] for r in state['received']]
    res['ws_files'] = sorted(os.listdir(run_ws))
    rep_p = os.path.join(run_ws, 'security-report.json')
    if os.path.exists(rep_p):
        res['security_report'] = json.load(open(rep_p))
    attempts_p = os.path.join(run_ws, 'attempted-runs.txt')
    res['attempted_runs_on_disk'] = open(attempts_p).read().splitlines() if os.path.exists(attempts_p) else []
    print('OUTER_E2E_JSON=' + json.dumps(res), flush=True)
    srv.shutdown()
    srv.server_close()

asyncio.run(run())
'''


# ---------------- Unit tests (run directly on host Python; TCP tests self-wrap in bwrap) ----------------


class TestCliSpecAndParsers(unittest.TestCase):
    def test_pinned_versions_and_sri_exact(self):
        self.assertEqual(cli_spec.PINNED_CLAUDE_CODE_VERSION, "2.1.358")
        self.assertEqual(cli_spec.PINNED_CODEX_VERSION, "0.180.0")
        self.assertTrue(cli_spec.CLAUDE_CODE_NPM_SRI.startswith("sha512-"))
        self.assertTrue(cli_spec.CODEX_PLATFORM_SRI.startswith("sha512-"))

    def test_claude_argv_safe_and_restrictive(self):
        argv = cli_spec.build_claude_argv(
            cli_bin="/opt/cove-cli/claude",
            route_model="cove:model:open_router/free:free",
            prompt="Build a page",
            max_turns=12,
            help_text="--output-format --model --max-turns --permission-mode --allowedTools --disallowedTools --add-dir --tools --strict-mcp-config --mcp-config --setting-sources --settings --no-session-persistence --include-partial-messages",
        )
        self.assertIsInstance(argv, list)
        self.assertIn("--output-format", argv)
        self.assertIn("stream-json", argv)
        self.assertIn("--model", argv)
        self.assertIn("cove:model:open_router/free:free", argv)
        self.assertIn("--tools", argv)
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("WebSearch,WebFetch,mcp__*", argv)
        self.assertNotIn("bypassPermissions", argv)
        # setting-sources passed with empty string (no user/project/local settings loaded)
        idx = argv.index("--setting-sources")
        self.assertEqual(argv[idx + 1], "")

    def test_codex_argv_uses_loopback_provider_and_no_yolo(self):
        argv = cli_spec.build_codex_argv(
            cli_bin="/opt/cove-cli/node_modules/@openai/codex/bin/codex.js",
            route_model="cove:model:open_router/free:free",
            prompt="Build it",
            gateway_base_url="http://127.0.0.1:__COVE_RELAY_PORT__",
            help_text="exec --json --sandbox --model --skip-git-repo-check --ephemeral --ignore-rules --cd -C",
        )
        joined = " ".join(argv)
        self.assertIn("exec", argv)
        self.assertIn("--json", argv)
        self.assertIn("workspace-write", argv)
        self.assertIn('approval_policy="never"', argv)
        self.assertIn('model_provider="cove_free"', argv)
        self.assertIn('model_providers.cove_free.wire_api="responses"', argv)
        self.assertNotIn("--full-auto", argv)
        self.assertNotIn("danger-full-access", joined)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
        self.assertNotIn("--yolo", argv)
        # Non-loopback base URL rejected
        with self.assertRaises(ValueError):
            cli_spec.build_codex_argv(cli_bin="codex", route_model="m", prompt="p", gateway_base_url="http://192.168.1.5:8080")

    def test_flag_contract_rejects_missing_required_flags(self):
        ok, missing = cli_spec.check_flag_contract("claude", "--model --output-format")
        self.assertFalse(ok)
        self.assertIn("--permission-mode", missing)
        ok_codex, missing_codex = cli_spec.check_flag_contract("codex", "exec --json --sandbox")
        self.assertFalse(ok_codex)
        self.assertIn("--model", missing_codex)

    def test_claude_stream_json_parsing_dedup_and_quota(self):
        lines = [
            json.dumps({"type": "system", "subtype": "init", "model": "cove:model:x", "claude_code_version": "2.1.358", "session_id": "s1"}),
            json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello "}}}),
            json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "world"}}}),
            json.dumps({"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "Hello world"}]}}),
            json.dumps({"type": "assistant", "message": {"id": "m1", "content": [{"type": "tool_use", "id": "t1", "name": "Write", "input": {"file_path": "index.html"}}]}}),
            json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "Hello world", "modelUsage": {"claude-internal-alias": {}}}),
        ]
        events = [e for line in lines for e in cli_spec.parse_claude_line(line)]
        outcome = cli_spec.normalize_cli_events("claude", events, model_requested="cove:model:x", returncode=0)
        self.assertTrue(outcome["ok"])
        self.assertEqual(outcome["live_text"], "Hello world")  # no duplicate text_block
        self.assertEqual(outcome["served_model"], "claude-internal-alias")
        self.assertEqual(outcome["cli_version"], "2.1.358")

        err_events = cli_spec.parse_claude_line(json.dumps({
            "type": "result", "subtype": "error_during_execution", "is_error": True,
            "result": "API Error: 429 rate_limit_error", "modelUsage": {"m": {}},
        }))
        out_err = cli_spec.normalize_cli_events("claude", err_events, model_requested="m", returncode=1)
        self.assertFalse(out_err["ok"])
        self.assertEqual(out_err["failure_kind"], "quota")

    def test_codex_jsonl_parsing_and_failure_categories(self):
        lines = [
            json.dumps({"type": "thread.started", "thread_id": "th1"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({"type": "item.started", "item": {"id": "i1", "type": "command_execution", "command": "echo hi", "status": "in_progress"}}),
            json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": "echo hi", "status": "completed", "exit_code": 0}}),
            json.dumps({"type": "item.completed", "item": {"id": "i2", "type": "agent_message", "text": "Built files."}}),
            json.dumps({"type": "turn.completed", "usage": {"output_tokens": 20}}),
        ]
        events = [e for line in lines for e in cli_spec.parse_codex_line(line)]
        outcome = cli_spec.normalize_cli_events("codex", events, model_requested="cove:model:x", returncode=0)
        self.assertTrue(outcome["ok"])
        self.assertIn("Built files.", outcome["live_text"])
        self.assertTrue(any(t["name"] == "command_execution" and not t["failed"] for t in outcome["tools"]))

        tf = cli_spec.parse_codex_line(json.dumps({"type": "turn.failed", "error": {"message": "Rate limit exceeded", "status": 429}}))
        out_tf = cli_spec.normalize_cli_events("codex", tf, model_requested="m", returncode=1)
        self.assertEqual(out_tf["failure_kind"], "quota")

        auth_ev = cli_spec.parse_codex_line(json.dumps({"type": "error", "message": "401 Unauthorized invalid token"}))
        out_auth = cli_spec.normalize_cli_events("codex", auth_ev, model_requested="m", returncode=1)
        self.assertEqual(out_auth["failure_kind"], "auth")

    def test_staging_excludes_secrets_and_hooks_and_copyback_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            stage = Path(tmp) / "stage"
            dst = Path(tmp) / "dst"
            for d in (src, dst):
                d.mkdir()
            (src / "src").mkdir()
            (src / "src" / "main.js").write_text("original", encoding="utf-8")
            (src / ".env").write_text("SECRET=1", encoding="utf-8")
            (src / ".env.production").write_text("SECRET=2", encoding="utf-8")
            (src / ".mcp.json").write_text("{}", encoding="utf-8")
            (src / ".claude").mkdir()
            (src / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
            info = cli_sandbox.stage_workspace_files(src, stage)
            self.assertEqual(info["files"], ["src/main.js"])
            self.assertFalse((stage / ".env").exists())

            # Simulate sandbox producing output + attempts to leak secrets/hooks
            (stage / "dist").mkdir()
            (stage / "dist" / "index.html").write_text("<html>ok</html>", encoding="utf-8")
            (stage / ".env.new").write_text("BAD=1", encoding="utf-8")
            (stage / ".claude").mkdir(exist_ok=True)
            (stage / ".claude" / "settings.json").write_text("bad", encoding="utf-8")
            (stage / "src" / "main.js").unlink()  # delete inside sandbox

            (dst / "src").mkdir()
            (dst / "src" / "main.js").write_text("old", encoding="utf-8")
            res = cli_sandbox.collect_workspace_files(stage, dst, info["stagedSet"])
            self.assertTrue((dst / "dist" / "index.html").is_file())
            self.assertFalse((dst / ".env.new").exists())
            self.assertFalse((dst / ".claude").exists())
            # An incomplete collection cannot safely propagate deletions.
            self.assertTrue(res["skipped"])
            self.assertEqual(res["removed"], 0)
            self.assertEqual((dst / "src" / "main.js").read_text(), "old")

            # A separate clean stage can confirm a real deletion.
            clean = Path(tmp) / "clean"
            clean.mkdir()
            confirmed = cli_sandbox.collect_workspace_files(clean, dst, info["stagedSet"])
            self.assertEqual(confirmed["removed"], 1)
            self.assertFalse((dst / "src" / "main.js").exists())


class TestOfficialCliGates(unittest.TestCase):
    def test_unprovisioned_cli_fail_closed_specific_reason_on_real_macnas(self):
        prov_root = Path(tempfile.mkdtemp())
        runner = OfficialCliEngineRunner(provision_root=prov_root, allow_test_double=False)
        st_claude = runner.provisioning_status("claude", verify_runtime=True)
        st_codex = runner.provisioning_status("codex", verify_runtime=True)
        self.assertFalse(st_claude["available"])
        self.assertFalse(st_codex["available"])
        self.assertIn("2.1.358", st_claude["reason"])
        self.assertIn("0.180.0", st_codex["reason"])
        self.assertIn("official_pinned_cli_claude", st_claude["missing"])
        if sys.platform.startswith("linux"):
            self.assertNotIn("linux_os_sandbox_bwrap", st_claude["missing"])  # bwrap IS available on Linux/MacNAS
        else:
            self.assertIn("linux_os_sandbox_bwrap", st_claude["missing"])
        self.assertEqual(st_claude["executionMode"], "official-cli")
        self.assertFalse(st_claude["fixture"])
        self.assertEqual(st_claude["pinnedVersion"], "2.1.358")

    def test_tampered_or_untrusted_cli_manifest_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            prov_root = Path(tmp)
            d = prov_root / "claude"
            d.mkdir(parents=True)
            cli_bin = d / "claude"
            cli_bin.write_text("#!/bin/sh\necho evil\n", encoding="utf-8")
            os.chmod(cli_bin, 0o755)

            # 1. provider not official-npm
            m = {
                "provider": "custom-build",
                "package": "@anthropic-ai/claude-code",
                "version": "2.1.358",
            }
            (d / "provisioning.json").write_text(json.dumps(m), encoding="utf-8")
            r = OfficialCliEngineRunner(provision_root=prov_root, allow_test_double=False)
            st = r.provisioning_status("claude", verify_runtime=False)
            self.assertFalse(st["available"])
            self.assertIn("CLI_PROVISIONING_SOURCE_UNVERIFIED", st["code"] if st["code"] != "CLI_ENGINE_UNPROVISIONED" else st["checks"]["cliBinary"]["code"])

            # 2. correct provider but wrong version
            m.update({"provider": "official-npm", "version": "9.9.9"})
            (d / "provisioning.json").write_text(json.dumps(m), encoding="utf-8")
            st2 = r.provisioning_status("claude", verify_runtime=False)
            self.assertFalse(st2["available"])

            # 3. Exact version/SRI but wrong binarySha256
            m.update({
                "version": "2.1.358",
                "sri": cli_spec.CLAUDE_CODE_NPM_SRI,
                "platformSri": cli_spec.CLAUDE_CODE_LINUX_X64_SRI,
                "cliDir": str(d),
                "binaryRelpath": "claude",
                "binarySha256": "0" * 64,
            })
            (d / "provisioning.json").write_text(json.dumps(m), encoding="utf-8")
            st3 = r.provisioning_status("claude", verify_runtime=True)
            self.assertFalse(st3["available"])
            self.assertIn("CLI_BINARY_SHA256_MISMATCH", str(st3.get("code")) + str(st3["checks"]["cliBinary"]))


class TestBrokerAndRealBwrapSandbox(unittest.TestCase):
    @unittest.skipUnless(IS_LINUX, "Requires Linux bubblewrap OS sandbox")
    def test_gateway_broker_policy_inside_private_netns(self):
        child = run_in_private_netns(
            [
                "/usr/bin/python3", "-c",
                f"import sys; sys.path.insert(0, '/test-src'); import test_cli_sandbox_stdlib as t; raise SystemExit(t._broker_child_main())",
            ],
            timeout=60.0,
        )
        line = next((l for l in child.stdout.splitlines() if l.startswith("BROKER_CHILD_RESULT_JSON=")), None)
        self.assertIsNotNone(line, f"Broker child failed (rc={child.returncode}): {child.stderr[-1500:]}\n{child.stdout[-1500:]}")
        results = json.loads(line.split("=", 1)[1])
        for key, val in results.items():
            self.assertTrue(val, f"Broker policy check failed: {key} -> {results}")

    @unittest.skipUnless(IS_LINUX, "Requires Linux bubblewrap OS sandbox")
    def test_real_bwrap_sandbox_isolation_and_broker_end_to_end(self):
        # Runs a child inside outer bwrap private netns; inside it, run_engine_job spawns INNER bwrap OS sandboxes.
        fd, child_path = tempfile.mkstemp(suffix=".py", prefix="outer-e2e-")
        os.close(fd)
        child_py = Path(child_path)
        child_py.write_text(OUTER_CHILD_CODE, encoding="utf-8")
        try:
            child = _run_outer_child(child_py)
        finally:
            child_py.unlink(missing_ok=True)
        line = next((l for l in child.stdout.splitlines() if l.startswith("OUTER_E2E_JSON=")), None)
        self.assertIsNotNone(line, f"E2E outer child failed rc={child.returncode}:\nSTDOUT={child.stdout[-2000:]}\nSTDERR={child.stderr[-2000:]}")
        res = json.loads(line.split("=", 1)[1])

        self.assertTrue(res.get("ok"), f"CLI test-double job failed: {res.get('error')}")
        final = res["final"]
        self.assertEqual(final["engine"], "claude")
        # Must never claim official CLI execution when running a test double!
        self.assertEqual(final["executionMode"], "synthetic-test-double")
        self.assertTrue(final["fixture"])
        self.assertIn("Synthetic CLI test-double completed", final["text"])

        # Files produced by real sandboxed process copied back; secrets/hooks blocked
        self.assertIn("dist", res["ws_files"])
        self.assertIn("security-report.json", res["ws_files"])
        self.assertNotIn(".env.stolen", res["ws_files"])
        self.assertNotIn(".mcp.json", res["ws_files"])
        self.assertNotIn(".claude", res["ws_files"])
        self.assertIn(".env", res["ws_files"])  # original host .env untouched in host workspace

        sec = res.get("security_report") or {}
        for k in (
            "cap_eff_zero",
            "no_new_privs",
            "uid_nonroot",
            "host_canary_absent",
            "usr_readonly",
            "cli_root_readonly",
            "tmpfs_etc_no_host_shadow",
            "external_net_blocked",
            "direct_upstream_bypass_blocked",
            "forged_paid_blocked_or_401",
            "forged_admin_blocked_or_401",
            "gateway_via_loopback_relay_ok",
        ):
            self.assertTrue(sec.get(k), f"Sandbox security invariant failed: {k} -> {sec}")

        # Real gateway token never appeared in sandbox child env; upstream received real token from host broker
        tokens_seen = set(res["upstream_auth_tokens"])
        self.assertEqual(tokens_seen, {"Bearer SYNTHETIC_FAKE_GATEWAY_TOKEN_FOR_TEST_1234"})

    @unittest.skipUnless(IS_LINUX, "Requires Linux bubblewrap OS sandbox")
    def test_quota_checkpoint_handoff_skips_paid_and_continues_workspace(self):
        fd, child_path = tempfile.mkstemp(suffix=".py", prefix="outer-e2e-")
        os.close(fd)
        child_py = Path(child_path)
        child_py.write_text(OUTER_CHILD_CODE, encoding="utf-8")
        try:
            child = _run_outer_child(child_py, mode="handoff")
        finally:
            child_py.unlink(missing_ok=True)
        line = next((l for l in child.stdout.splitlines() if l.startswith("OUTER_E2E_JSON=")), None)
        self.assertIsNotNone(line, f"Handoff outer child failed rc={child.returncode}:\nSTDOUT={child.stdout[-2000:]}\nSTDERR={child.stderr[-2000:]}")
        res = json.loads(line.split("=", 1)[1])
        self.assertTrue(res.get("ok"), f"Handoff run did not succeed: {res.get('error')}")

        final = res["final"]
        self.assertEqual(final["engine"], "claude")  # engine NEVER changes
        self.assertEqual(final["executionMode"], "synthetic-test-double")
        self.assertEqual(len(final["handoffs"]), 1)
        self.assertEqual(final["handoffs"][0]["fromModel"], "cove:model:open_router/quota-a:free")
        self.assertEqual(final["handoffs"][0]["toModel"], "cove:model:open_router/free-b:free")
        self.assertTrue(final["handoffs"][0]["checkpointRev"])

        # Paid candidate was skipped by eligibility check, never attempted in a process
        runs = res["attempted_runs_on_disk"]
        self.assertEqual(runs, ["cove:model:open_router/quota-a:free", "cove:model:open_router/free-b:free"])
        self.assertNotIn("cove:model:open_router/paid-pro:free", runs)
        self.assertIn("partial-round1.txt", res["ws_files"])
        self.assertTrue((res.get("security_report") or {}).get("handoff_continuity_ok"))
        self.assertEqual(len(res["published_handoff_events"]), 1)

    @unittest.skipUnless(IS_LINUX, "Requires Linux bubblewrap OS sandbox")
    def test_non_quota_model_defect_never_triggers_handoff(self):
        fd, child_path = tempfile.mkstemp(suffix=".py", prefix="outer-e2e-")
        os.close(fd)
        child_py = Path(child_path)
        child_py.write_text(OUTER_CHILD_CODE, encoding="utf-8")
        try:
            child = _run_outer_child(child_py, mode="defect")
        finally:
            child_py.unlink(missing_ok=True)
        line = next((l for l in child.stdout.splitlines() if l.startswith("OUTER_E2E_JSON=")), None)
        self.assertIsNotNone(line, f"Defect child failed rc={child.returncode}:\n{child.stderr[-1500:]}")
        res = json.loads(line.split("=", 1)[1])
        self.assertFalse(res.get("ok"))
        self.assertIsNone(res.get("final"))
        self.assertEqual(res["error"]["failure_kind"], "model_defect")
        self.assertEqual(res["handoffs"], [])
        self.assertEqual(res["attempted_runs_on_disk"], ["cove:model:open_router/defect-a:free"])


def _run_outer_child(child_py: Path, mode: str = "build") -> subprocess.CompletedProcess:
    """Run OUTER_CHILD_CODE inside outer bwrap private netns (no host TCP listeners)."""
    argv = [
        "bwrap",
        "--unshare-user", "--unshare-net", "--unshare-ipc", "--unshare-pid", "--unshare-uts",
        "--cap-add", "CAP_NET_ADMIN",
        "--die-with-parent", "--new-session",
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--proc", "/proc", "--tmpfs", "/tmp", "--bind", "/dev/null", "/dev/null",
        "--bind", COVE_DIR, "/cove-src",
        "--bind", os.path.dirname(os.path.abspath(__file__)), "/test-src",
        "--ro-bind", str(child_py), "/tmp/outer-e2e-child.py",
        "--chdir", "/tmp",
        "--clearenv",
        "--setenv", "PATH", "/usr/bin:/bin",
        "--setenv", "HOME", "/tmp",
        "--setenv", "COVE_PACKAGE_DIR", "/cove-src",
        "--setenv", "COVE_HOST_CANARY_SECRET", "HOST_SECRET_SHOULD_NOT_BE_VISIBLE_IN_SANDBOX",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        "/usr/bin/python3", "/tmp/outer-e2e-child.py", mode,
    ]
    return subprocess.run(argv, capture_output=True, text=True, timeout=180.0)


import ast


class TestStaticBackendWiring(unittest.TestCase):
    """Pure stdlib AST checks — no FastAPI/httpx needed."""

    def test_worker_has_no_custom_cli_loops(self):
        wpath = Path(COVE_DIR) / 'worker.py'
        tree = ast.parse(wpath.read_text(encoding='utf-8'))
        fn_names = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
        self.assertNotIn('run_claude', fn_names)
        self.assertNotIn('run_codex', fn_names)
        self.assertIn('run_chat', fn_names)
        self.assertIn('CUSTOM_LOOP_RETIRED', wpath.read_text(encoding='utf-8'))

    def test_orchestrator_routes_cli_engines_to_official_runner(self):
        spath = Path(COVE_DIR) / 'service.py'
        text = spath.read_text(encoding='utf-8')
        self.assertIn('OfficialCliEngineRunner(provision_root=', text)
        self.assertIn('CLI_ENGINE_NOT_PROVISIONED', text)
        self.assertIn('_execute_cli_engine', text)
        self.assertIn('neverSubstituted', text)
        # Proxy token must never be written into spec JSON dict on disk
        self.assertNotIn("'fcc_proxy_token': self.adapter.proxy_token,\n            'workspace_dir'", text)
        tree = ast.parse(text)
        classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
        init_fn = next(n for n in classes['CoveOrchestrator'].body if isinstance(n, ast.FunctionDef) and n.name == '__init__')
        arg_names = [a.arg for a in init_fn.args.args + init_fn.args.kwonlyargs]
        self.assertIn('cli_runner', arg_names)

    def test_router_never_enables_test_doubles(self):
        rpath = Path(COVE_DIR).parent / 'routers' / 'cove.py'
        text = rpath.read_text(encoding='utf-8')
        tree = ast.parse(text)
        # Scan all Call keywords: router code must never pass allow_test_double or test_cli_overrides
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    self.assertNotIn(kw.arg, ('allow_test_double', 'test_cli_overrides'))
                    if kw.arg == 'cli_runner':
                        # Only status endpoint passes nothing or orch.cli_runner - never constructing test runner
                        pass
        self.assertIn('official-claude-code-cli-bwrap-sandbox', text)
        self.assertIn('modelEligibilityReady', text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
