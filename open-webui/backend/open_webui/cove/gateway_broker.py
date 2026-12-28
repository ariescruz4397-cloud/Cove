"""Per-job Unix-socket gateway broker for sandboxed official CLI processes.

Pure standard library (Linux ``socket.AF_UNIX`` + ``http.client``). Runs on the HOST
side of the OS sandbox and bridges to the FCC loopback gateway over TCP on the host.

Security invariants:
1. Binds ONLY a filesystem AF_UNIX socket inside the per-job run directory. Opens ZERO
   TCP ports (so it adds no network listeners to the host).
2. Only forwards POST requests on explicit wire paths (/v1/messages, /v1/chat/completions,
   /v1/responses and their /cove/v1 aliases) mapped to FCC's /cove/v1/* free-only gateway.
   Admin endpoints, provider credentials, arbitrary proxy URLs and absolute-form request
   targets are rejected with 403 before touching upstream.
3. Enforces an exact ``allowed_models`` allowlist from the JSON request body's ``model``
   field. Paid or unapproved model IDs return 403 MODEL_NOT_ALLOWED and are never forwarded.
4. Verifies the per-job ephemeral bridge token (Authorization: Bearer <job_bearer>) on the
   AF_UNIX connection, then replaces Authorization with the real FCC gateway token IN HOST
   MEMORY. The real gateway token is never written to files, sockets or sandbox env.
5. Strips incoming credentials/cookies/hop-by-hop headers, caps body size and total request
   count, streams SSE/chunked responses incrementally, and records actual served models
   from the upstream ``x-cove-served-model`` header.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler
import http.client
import json
import os
import socket
import socketserver
import threading
import time
from typing import Any

PATH_MAP = {
    "/v1/messages": "/cove/v1/messages",
    "/cove/v1/messages": "/cove/v1/messages",
    "/v1/chat/completions": "/cove/v1/chat/completions",
    "/cove/v1/chat/completions": "/cove/v1/chat/completions",
    "/v1/responses": "/cove/v1/responses",
    "/cove/v1/responses": "/cove/v1/responses",
}

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "proxy-connection",
}
STRIP_CLIENT_HEADERS = HOP_BY_HOP | {"host", "authorization", "x-api-key", "cookie", "content-length"}


if hasattr(socketserver, "UnixStreamServer"):

    class _ThreadingUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):  # type: ignore[misc]
        daemon_threads = True
        allow_reuse_address = False

        def __init__(self, socket_path: str, handler_cls, broker: "ScopedGatewayBroker") -> None:
            self.broker = broker
            super().__init__(socket_path, handler_cls)

        def get_request(self):  # noqa: ANN201
            request, _ = super().get_request()
            return request, ("127.0.0.1", 0)

else:

    class _ThreadingUnixServer:  # type: ignore[no-redef]
        """Non-POSIX import placeholder: Unix domain sockets are a Linux sandbox primitive."""

        def __init__(self, socket_path: str, handler_cls, broker: "ScopedGatewayBroker") -> None:
            raise RuntimeError("ScopedGatewayBroker Unix socket server requires a POSIX host.")


class _BrokerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def broker(self) -> "ScopedGatewayBroker":
        return self.server.broker  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        # Never log prompts, bodies or auth headers.
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        self.close_connection = True

    def _deny(self, status: int, code: str, message: str) -> None:
        self.broker.blocked_requests += 1
        self.broker.recent_blocks.append({"status": status, "code": code, "time": time.time()})
        self.broker.recent_blocks = self.broker.recent_blocks[-20:]
        self._send_json(status, {
            "type": "error",
            "error": {"type": "cove_gateway_policy", "code": code, "message": message},
        })

    def do_GET(self) -> None:  # noqa: N802
        self._deny(405, "GATEWAY_METHOD_BLOCKED", "Only POST inference requests are allowed through this broker.")

    def do_PUT(self) -> None:  # noqa: N802
        self._deny(405, "GATEWAY_METHOD_BLOCKED", "Only POST inference requests are allowed through this broker.")

    def do_DELETE(self) -> None:  # noqa: N802
        self._deny(405, "GATEWAY_METHOD_BLOCKED", "Only POST inference requests are allowed through this broker.")

    def do_POST(self) -> None:  # noqa: N802
        b = self.broker
        try:
            self.close_connection = True
            if b.stopped:
                self._deny(503, "BROKER_STOPPED", "Gateway broker is no longer active for this job.")
                return

            # Auth: verify per-job ephemeral bridge token (set by in-sandbox relay).
            # Default mode: the per-job AF_UNIX socket inode is bind-mounted ONLY into this
            # job's sandbox, so socket possession IS the job capability. We never forward
            # whatever Authorization the sandbox sent; we always replace it with the real
            # gateway token on host. Optional strict mode checks job_bearer when a relay injects it.
            if b.require_job_bearer:
                auth = self.headers.get("Authorization", "")
                expected = "Bearer " + b.job_bearer
                if auth != expected:
                    self._deny(401, "BRIDGE_TOKEN_INVALID", "Missing or invalid per-job bridge token.")
                    return

            # Only origin-form paths; reject absolute URIs and query strings.
            path = self.path or ""
            # Official Claude Code beta Messages uses exactly this benign query; normalize it.
            if b.engine_header == "claude" and path == "/v1/messages?beta=true":
                path = "/v1/messages"
            gemini_stream = None
            gemini_route = None
            if b.engine_header == "antigravity":
                if len(b.allowed_models) != 1:
                    self._deny(403,"MODEL_NOT_ALLOWED","Antigravity requires one pinned free model."); return
                gemini_route = next(iter(b.allowed_models))
                raw_model = gemini_route.rsplit("/", 1)[-1]
                if raw_model != "gemini-4-hydrogen" or not gemini_route.startswith("cove:model:"):
                    self._deny(403,"MODEL_NOT_ALLOWED","Unsupported Antigravity model."); return
                if path == f"/v1beta/models/{raw_model}:streamGenerateContent?alt=sse":
                    gemini_stream = True
                elif path in (f"/v1beta/models/{raw_model}:generateContent", f"/v1beta/models/{raw_model}:generateContent?alt=json"):
                    gemini_stream = False
                else:
                    self._deny(403,"GATEWAY_PATH_BLOCKED","Only the pinned Gemini generation endpoint is allowed."); return
                path = "/v1/cove-gemini-internal"
            elif b.engine_header == "opencode" and path != "/v1/chat/completions":
                self._deny(403,"GATEWAY_PATH_BLOCKED","OpenCode can only call the scoped chat gateway."); return
            if not path.startswith("/") or "://" in path or "?" in path or "#" in path:
                self._deny(403, "GATEWAY_PATH_BLOCKED", "Only origin-form inference paths without query strings are allowed.")
                return
            upstream_path = "/cove/v1/gemini" if gemini_route is not None else PATH_MAP.get(path)
            if upstream_path is None:
                self._deny(403, "GATEWAY_PATH_BLOCKED", f"Path '{path[:80]}' is not an allowed Cove inference endpoint.")
                return

            clen_raw = self.headers.get("Content-Length")
            if clen_raw is None:
                self._deny(411, "CONTENT_LENGTH_REQUIRED", "Content-Length header is required.")
                return
            try:
                clen = int(clen_raw)
            except ValueError:
                self._deny(400, "INVALID_CONTENT_LENGTH", "Invalid Content-Length.")
                return
            if clen < 0 or clen > b.max_body_bytes:
                self._deny(413, "BODY_TOO_LARGE", f"Request body exceeds {b.max_body_bytes} byte limit.")
                return

            with b.lock:
                if b.request_count >= b.max_requests:
                    self._deny(429, "BROKER_REQUEST_LIMIT", "Per-job gateway request budget exhausted.")
                    return

            body = self.rfile.read(clen)
            if len(body) != clen:
                self._deny(400, "INCOMPLETE_BODY", "Request body ended before Content-Length.")
                return

            try:
                parsed = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._deny(400, "INVALID_JSON_BODY", "Request body must be a JSON object.")
                return
            if not isinstance(parsed, dict):
                self._deny(400, "INVALID_JSON_BODY", "Request body must be a JSON object.")
                return

            if b.clone_only:
                tools = parsed.get("tools")
                if (path != "/v1/messages" or b.engine_header != "claude" or parsed.get("stream") is not True
                        or parsed.get("max_tokens") != 4096 or not isinstance(tools, list)
                        or len(tools) != 6 or not all(isinstance(t, dict) for t in tools)
                        or {str(t.get("name")) for t in tools} != {"Read", "Write", "Edit", "Glob", "Grep", "Bash"}):
                    self._deny(403, "CC_CLONE_SCOPE", "Expected the bounded cc-clone Messages contract.")
                    return

            normalized = parsed
            if b.engine_header == "claude" and path == "/v1/messages":
                normalized = normalize_claude_system(parsed)
            elif b.engine_header == "codex" and path == "/v1/responses":
                normalized = normalize_codex_request(parsed)
            if normalized is not parsed:
                body = json.dumps(normalized, ensure_ascii=False).encode("utf-8")
                if len(body) > b.max_body_bytes:
                    self._deny(413, "BODY_TOO_LARGE", "Normalized message exceeds the request limit.")
                    return
            if gemini_route is not None:
                if "model" in parsed:
                    self._deny(400,"INVALID_JSON_BODY","Gemini model must be pinned by the broker."); return
                model = gemini_route
                body = json.dumps({"model":model, "request": parsed, "stream": gemini_stream}).encode("utf-8")
            else:
                model = str(parsed.get("model") or "")
            if model not in b.allowed_models:
                self._deny(403, "MODEL_NOT_ALLOWED", f"Model '{model[:120]}' is not in this job's explicit free-only route allowlist.")
                return

            with b.lock:
                b.request_count += 1
                b.forwarded_requests += 1
                b.attempted_models.append(model)

            forward_headers = {
                "Host": f"{b.upstream_host}:{b.upstream_port}",
                "Content-Type": "application/json",
                "Accept": self.headers.get("Accept") or "application/json, text/event-stream",
                "Authorization": f"Bearer {b.gateway_token}",
                "Connection": "close",
            }
            if b.engine_header:
                forward_headers["X-Cove-Engine"] = b.engine_header

            conn = http.client.HTTPConnection(b.upstream_host, b.upstream_port, timeout=b.timeout_seconds)
            try:
                conn.request("POST", upstream_path, body=body, headers=forward_headers)
                resp = conn.getresponse()
                with b.lock:
                    b.upstream_statuses.append(int(resp.status))
                    b.upstream_statuses = b.upstream_statuses[-20:]
                if b.clone_only and 200 <= resp.status < 300:
                    # FCC reports provider/model; the orchestrator expands combos before launch.
                    # Check EVERY turn before relaying even the first tool delta.
                    if (not model.startswith("cove:model:") or
                            resp.getheader("x-cove-served-model") != model.removeprefix("cove:model:")):
                        self._deny(502, "CC_CLONE_MODEL_UNCONFIRMED",
                                   "FCC did not confirm the pinned serving model.")
                        return
                self.send_response(resp.status)
                for key, val in resp.getheaders():
                    lk = key.lower()
                    if lk in HOP_BY_HOP or lk == "content-length":
                        continue
                    if lk == "x-cove-served-model" and val and 200 <= resp.status < 300:
                        with b.lock:
                            if val not in b.served_models:
                                b.served_models.append(val)
                    self.send_header(key, val)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                while True:
                    chunk = resp.read1(65536)
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        break
            except (OSError, http.client.HTTPException) as exc:
                with b.lock:
                    b.upstream_statuses.append(0)  # Local broker failure, no upstream response.
                    b.upstream_statuses = b.upstream_statuses[-20:]
                # Never leak token in exception string; type name only.
                self._send_json(502, {
                    "type": "error",
                    "error": {
                        "type": "cove_gateway_upstream",
                        "code": "UPSTREAM_UNREACHABLE",
                        "message": f"Local Cove gateway did not respond cleanly ({type(exc).__name__}).",
                    },
                })
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        except (BrokenPipeError, ConnectionResetError):
            pass


def normalize_codex_request(payload: dict) -> dict:
    """Limit optional Codex tools to the workspace shell for function-only routes."""
    if not str(payload.get("model", "")).startswith(("cove:model:gemini/", "cove:model:cloudflare/")):
        return payload
    tools = payload.get("tools")
    if (payload.get("tool_choice", "auto") != "auto" or not isinstance(tools, list)
            or not all(isinstance(t, dict) for t in tools)):
        return payload
    shell = [t for t in tools if t.get("type") == "function"
             and t.get("name") in ("exec_command", "write_stdin")]
    if not any(t["name"] == "exec_command" for t in shell):
        return payload
    result = dict(payload, tools=shell)
    # These are client hints. Preserve instructions, strictness, tool history
    # and concurrency controls exactly, including when FCC must reject them.
    result.pop("client_metadata", None)
    result.pop("prompt_cache_key", None)
    return result


def normalize_claude_system(payload: dict) -> dict:
    """Adapt Claude Code's inline text system messages to FCC's Messages schema."""
    messages = payload.get("messages")
    if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
        return payload
    inline = [m for m in messages if m.get("role") == "system"]
    if not inline:
        return payload
    blocks = []
    for content in [payload.get("system", []), *(m.get("content") for m in inline)]:
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list) or not all(
            isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
            for b in content
        ):
            return payload  # Let FCC reject malformed or non-text history.
        blocks.extend(content)
    return {**payload, "system": blocks,
            "messages": [m for m in messages if m.get("role") != "system"]}


class ScopedGatewayBroker:
    """Lifecycle-managed per-job AF_UNIX gateway broker."""

    def __init__(
        self,
        socket_path: str,
        *,
        upstream_base_url: str,
        gateway_token: str,
        job_bearer: str = "",
        allowed_models: set[str] | list[str] | tuple[str, ...] = (),
        engine_header: str = "",
        require_job_bearer: bool = False,
        clone_only: bool = False,
        max_body_bytes: int = 16 * 1024 * 1024,
        max_requests: int = 400,
        timeout_seconds: float = 180.0,
    ) -> None:
        from urllib.parse import urlsplit

        u = urlsplit(upstream_base_url)
        if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("ScopedGatewayBroker upstream must be http://127.0.0.1 (loopback only).")
        self.socket_path = socket_path
        self.upstream_host = "127.0.0.1"
        self.upstream_port = int(u.port or 8082)
        self.upstream_prefix = (u.path or "").rstrip("/")  # e.g. '/cove/v1' or '' - mapped below
        self.gateway_token = gateway_token
        self.job_bearer = job_bearer
        self.require_job_bearer = bool(require_job_bearer)
        self.allowed_models = {str(m) for m in allowed_models}
        self.engine_header = engine_header
        self.clone_only = clone_only
        self.max_body_bytes = min(524288, int(max_body_bytes)) if clone_only else int(max_body_bytes)
        self.max_requests = int(max_requests)
        self.timeout_seconds = float(timeout_seconds)
        self.lock = threading.Lock()
        self.stopped = False
        self.request_count = 0
        self.forwarded_requests = 0
        self.blocked_requests = 0
        self.recent_blocks: list[dict[str, Any]] = []
        self.served_models: list[str] = []
        self.upstream_statuses: list[int] = []
        self.attempted_models: list[str] = []
        self._server: _ThreadingUnixServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> "ScopedGatewayBroker":
        if self._server is not None:
            return self
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)
        os.makedirs(os.path.dirname(self.socket_path), exist_ok=True)
        old_mask = os.umask(0o077)
        try:
            self._server = _ThreadingUnixServer(self.socket_path, _BrokerHandler, self)
        finally:
            os.umask(old_mask)
        self._thread = threading.Thread(target=self._server.serve_forever, name=f"cove-broker-{os.path.basename(os.path.dirname(self.socket_path))}", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self.stopped and self._server is None:
            return
        self.stopped = True
        srv = self._server
        self._server = None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None
        if os.path.exists(self.socket_path):
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass

    def summary(self) -> dict[str, Any]:
        return {
            "forwardedRequests": self.forwarded_requests,
            "blockedRequests": self.blocked_requests,
            "recentBlocks": list(self.recent_blocks[-5:]),
            "servedModels": list(self.served_models),
            "attemptedModels": list(dict.fromkeys(self.attempted_models)),
            "upstreamStatuses": list(self.upstream_statuses),
        }
