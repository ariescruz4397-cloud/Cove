"""Cove CLI specifications, argv builders and JSONL event parsers.

Pure standard library (no FastAPI / httpx imports) so it runs on any Linux Python 3.11+.

This module NEVER impersonates the official CLIs:
- Engine ``claude`` maps to the private cc-clone runtime. Legacy argv is fixture-only.
- Engine ``codex`` maps ONLY to the official OpenAI Codex CLI binary.
- Synthetic test doubles are gated behind ``allow_test_double`` (never enabled by the HTTP
  router) and always label results with ``execution_mode='synthetic-test-double'`` and
  ``fixture=True``.
"""

from __future__ import annotations

import json
import re
from typing import Any

# Verified against npm registry metadata (read-only `npm view` on 2026-12-24).
PINNED_CLAUDE_CODE_VERSION = "2.1.358"
CLAUDE_CODE_NPM_PACKAGE = "@anthropic-ai/claude-code"
CLAUDE_CODE_NPM_SRI = (
    "sha512-vOhjx8df1dHH0dG1bIX7ww+xQaYmbZYbAgwHYNZzLPq78/iDfGthO9tBUbtu2sSuLacgtzAUTRrjlXWq/KfX6A=="
)
CLAUDE_CODE_LINUX_X64_PACKAGE = "@anthropic-ai/claude-code-linux-x64"
CLAUDE_CODE_LINUX_X64_VERSION = "2.1.358"
CLAUDE_CODE_LINUX_X64_SRI = (
    "sha512-hJzq7K+oWwLZAe6VlpCAvk2WE3ZQKybzSveBE3a+9VD5ICQHkoc+J5wu1aiabJuTafMImHES9i9CQYI6LfF1KA=="
)

PINNED_CODEX_VERSION = "0.180.0"
CODEX_NPM_PACKAGE = "@openai/codex"
CODEX_NPM_SRI = (
    "sha512-zzTQhaseqFwVMeOSQmZEsNfdB/WfNwntpu2AQ9LBpolgdCPJswsdPSbjqT4e4jzrUjM/bcNyCtzoVEfk3UUNXA=="
)
CODEX_PLATFORM_PACKAGE = "@openai/codex-linux-x64"  # alias of @openai/codex@0.180.0-linux-x64
CODEX_PLATFORM_REAL_VERSION = "0.180.0-linux-x64"
CODEX_PLATFORM_SRI = (
    "sha512-J4NDVus5omTCK+onN+a8KFUcXmP2ddc3FB/FPikrGQfIU5eJyMZ/5gu5bvp49+9pbbvx2YwO6VDMqmT+arcyQg=="
)
CODEX_MIN_NODE = ">=16"
CLAUDE_MIN_NODE = ">=18.0.0"

PINNED_VERSIONS = {
    "claude": "0.1.0-cove.46441cb",
    "codex": PINNED_CODEX_VERSION,
    "opencode": "2.3.2",
    "antigravity": "1.6.4",
}

# Never staged into the CLI sandbox and never copied back into project workspace.
CLI_BLOCKED_PARTS = {
    ".git",
    ".cove",
    ".cove-sandbox",
    "__pycache__",
    ".claude",
    ".codex",
    ".opencode",
    ".gemini",
    ".antigravity",
    "opencode.json",
    "opencode.jsonc",
    ".mcp.json",
    "node_modules",
}
CLI_BLOCKED_PREFIXES = (".env",)

# Flags verified from official docs; preflight checks actual `<cli> --help` inside a
# network-isolated throwaway sandbox before enabling an engine.
CLAUDE_CORE_HELP_TOKENS = (
    "--output-format",
    "--model",
    "--permission-mode",
    "--allowedTools",
    "--disallowedTools",
    "--add-dir",
)
CLAUDE_OPTIONAL_HELP_FLAGS = {
    "partial_messages": "--include-partial-messages",
    "tools_restriction": "--tools",
    "strict_mcp": "--strict-mcp-config",
    "mcp_config": "--mcp-config",
    "setting_sources": "--setting-sources",
    "no_session_persistence": "--no-session-persistence",
    "settings": "--settings",
}

CODEX_EXEC_CORE_HELP_TOKENS = ("exec", "--json", "--sandbox", "--model")
CODEX_EXEC_OPTIONAL_HELP_FLAGS = {
    "skip_git": "--skip-git-repo-check",
    "ephemeral": "--ephemeral",
    "ignore_rules": "--ignore-rules",
    "cd": "--cd",
    "cd_short": "-C",
    "config": "--config",
}


def build_claude_argv(
    *,
    cli_bin: str,
    route_model: str,
    prompt: str,
    max_turns: int = 20,
    workdir: str = "/workspace",
    help_text: str | None = None,
) -> list[str]:
    """Exact non-interactive Claude Code CLI argument vector (shell=False).

    Route model is passed explicitly via ``--model`` (overrides ``ANTHROPIC_MODEL``
    per official CLI reference) and also enforced server-side by the gateway broker.
    """
    argv = [
        cli_bin,
        "-p",
        prompt,
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        route_model,
        "--permission-mode",
        "acceptEdits",
        "--allowedTools",
        "Read,Write,Edit,Glob,Grep,Bash",
        "--disallowedTools",
        "WebSearch,WebFetch,mcp__*",
        "--add-dir",
        workdir,
    ]
    help_known = help_text is not None

    def has(flag: str) -> bool:
        return flag in help_text if help_known else True

    if has("--tools"):
        argv += ["--tools", "Read,Write,Edit,Glob,Grep,Bash"]
    if has("--strict-mcp-config"):
        argv += ["--strict-mcp-config"]
    if has("--mcp-config"):
        argv += ["--mcp-config", '{"mcpServers":{}}']
    if has("--setting-sources"):
        # Empty setting sources list prevents user/project/local settings & hooks from loading.
        argv += ["--setting-sources", ""]
    if has("--settings"):
        argv += ["--settings", '{"includeCoAuthoredBy":false}']
    if has("--no-session-persistence"):
        argv += ["--no-session-persistence"]
    if has("--include-partial-messages"):
        argv += ["--include-partial-messages"]
    return argv


def build_codex_argv(
    *,
    cli_bin: str,
    route_model: str,
    prompt: str,
    gateway_base_url: str,
    workdir: str = "/workspace",
    help_text: str | None = None,
) -> list[str]:
    """Exact non-interactive Codex CLI (`codex exec`) argument vector (shell=False).

    Uses a custom `cove_free` model provider pointed ONLY at the sandbox's private
    loopback relay (`http://127.0.0.1:<port>/v1`) which forwards exclusively to the
    per-job Unix-socket gateway broker. `--full-auto` (removed upstream) and
    `--dangerously-bypass-*` flags are NEVER used. Sandbox policy is workspace-write
    enforced by our outer OS bwrap sandbox as well.
    """
    base = gateway_base_url.rstrip("/")
    if not base.startswith("http://127.0.0.1:"):
        raise ValueError("Codex CLI base_url inside sandbox must use private loopback 127.0.0.1")

    help_known = help_text is not None

    def has(flag: str) -> bool:
        return flag in help_text if help_known else True

    argv = [cli_bin, "exec", "--json"]
    if has("--skip-git-repo-check"):
        argv.append("--skip-git-repo-check")
    if has("--ephemeral"):
        argv.append("--ephemeral")
    if has("--ignore-rules"):
        argv.append("--ignore-rules")
    if has("--cd"):
        argv += ["--cd", workdir]
    elif has("-C"):
        argv += ["-C", workdir]
    argv += [
        "--model",
        route_model,
        "--sandbox",
        "workspace-write",
        "-c",
        'approval_policy="never"',
        "-c",
        'model_provider="cove_free"',
        "-c",
        'model_providers.cove_free.name="Cove Free Relay"',
        "-c",
        'features.unified_exec=true',
        "-c",
        'features.shell_tool=true',
        "-c",
        f'model_providers.cove_free.base_url="{base}/v1"',
        "-c",
        'model_providers.cove_free.env_key="CODEX_API_KEY"',
        "-c",
        'model_providers.cove_free.wire_api="responses"',
        prompt,
    ]
    return argv


def check_flag_contract(engine: str, help_text: str) -> tuple[bool, list[str]]:
    """Return (ok, missing_tokens) for required flags in `<cli> --help` output."""
    if engine == "claude":
        missing = [tok for tok in CLAUDE_CORE_HELP_TOKENS if tok not in help_text]
        return (not missing), missing
    if engine == "codex":
        missing = [tok for tok in CODEX_EXEC_CORE_HELP_TOKENS if tok not in help_text]
        return (not missing), missing
    if engine in ("opencode", "antigravity"):
        tokens = ("--standalone", "--format", "--model", "--agent") if engine == "opencode" else ("--no-server", "--settings", "--output-format", "--model", "--mode", "--disable-slash-commands")
        missing = [tok for tok in tokens if tok not in help_text]
        return not missing, missing
    return False, ["UNSUPPORTED_ENGINE"]


def build_claude_env(relay_base_url: str, config_dir: str = "/tmp/claude-config") -> dict[str, str]:
    """Environment additions for Claude Code inside private netns sandbox."""
    return {
        "ANTHROPIC_BASE_URL": relay_base_url,
        "ANTHROPIC_AUTH_TOKEN": "cove-local-relay-placeholder",
        "ANTHROPIC_MODEL": "",  # overridden explicitly by --model on argv; left blank to avoid overrides
        "CLAUDE_CONFIG_DIR": config_dir,
        "DISABLE_TELEMETRY": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }


def build_codex_env() -> dict[str, str]:
    """Environment additions for Codex inside private netns sandbox.

    CODEX_API_KEY is a NON-SECRET marker required by the custom provider's `env_key`
    field; the loopback relay replaces the Authorization header with the per-job
    bridge token and the host broker injects the real gateway token outside the sandbox.
    """
    return {"CODEX_API_KEY": "cove-local-relay-placeholder", "CODEX_HOME": "/var/lib/cove-cli-home"}


def antigravity_model_label(route_model: str) -> str:
    # Only an actual supported, explicit Gemini route. Never alias unrelated models.
    if not route_model.startswith("cove:model:") or route_model.rsplit("/", 1)[-1] != "gemini-4-hydrogen":
        raise ValueError("Antigravity requires an eligible Gemini 4 Hydrogen route.")
    return "Gemini 4 Hydrogen (Low)"


def build_opencode_config(route_model: str, relay_base: str) -> dict[str, Any]:
    if not relay_base.startswith("http://127.0.0.1:") or not route_model.startswith("cove:model:"):
        raise ValueError("OpenCode requires a pinned free route and private loopback broker.")
    return {
        "model": "cove/selected",
        "providers": {"cove": {"name": "Cove Free Router", "package": "@opencode/ai/providers/openai-compatible",
            "env": ["OPENCODE_API_KEY"], "settings": {"baseURL": relay_base + "/v1", "apiKey": "{env:OPENCODE_API_KEY}"},
            "models": {"selected": {"modelID": route_model,
                "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
                "limit": {"context": 32768, "output": 8192}}}}},
        "update": "disable",
        "policies": [
            {"action": "provider.use", "resource": "*", "effect": "deny"},
            {"action": "provider.use", "resource": "cove", "effect": "allow"},
            {"action": "tool.use", "resource": "external_directory:*", "effect": "deny"},
            {"action": "tool.use", "resource": "webfetch:*", "effect": "deny"},
            {"action": "tool.use", "resource": "websearch:*", "effect": "deny"},
        ],
    }


def build_opencode_argv(cli_bin: str, prompt: str) -> list[str]:
    return [cli_bin, "--standalone", "run", "--format", "json", "--model", "cove/selected", "--agent", "build", "--archived", "--", prompt]


def build_antigravity_argv(cli_bin: str, route_model: str, prompt: str) -> list[str]:
    settings = {"modelProvider": "gemini", "trustedWorkspaces": ["/workspace"],
                "permissions": {"allow": ["command(node --check *)", "command(python3 -m unittest *)", "command(npm test)", "command(npm run test)", "command(git status)"]}}
    return [cli_bin, "--no-server", "--settings", json.dumps(settings), "--mode", "accept-edits",
            "--disable-slash-commands", "--output-format", "stream-json", "--model",
            antigravity_model_label(route_model), "-p", prompt]


def _extract_tool_detail(obj: dict[str, Any], keys: tuple[str, ...], limit: int = 200) -> str:
    """Reusable safe tool-detail extractor across all coding engines."""
    for key in keys:
        val = obj.get(key)
        if val:
            return str(val)[:limit]
    return ""


def _sanitize_usage(raw: Any) -> dict[str, int]:
    """Extract only safe integer token counters from provider usage metadata."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for key in ("input_tokens", "output_tokens", "reasoning_tokens", "total_tokens", "prompt_tokens", "completion_tokens"):
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            out[key] = val
    details = raw.get("output_tokens_details")
    if isinstance(details, dict):
        rt = details.get("reasoning_tokens")
        if isinstance(rt, int) and not isinstance(rt, bool) and rt >= 0 and "reasoning_tokens" not in out:
            out["reasoning_tokens"] = rt
    return out


def classify_failure_text(text: str, http_status: int | None = None) -> tuple[str, str]:
    """Map error text/status to (failure_kind, code) without conflating quota with model defects."""
    t = (text or "").lower()
    if http_status == 429 or re.search(r"\b429\b", t) or any(k in t for k in (
        "rate_limit", "rate limit", "quota", "overloaded_error",
        "usage limit", "too many requests", "insufficient credit", "insufficient credits",
        "credit limit", "credits exhausted", "out of credits",
    )):
        return "quota", "CLI_QUOTA_OR_RATE_LIMIT"
    if http_status in (401, 403) or re.search(r"\b(401|403)\b", t) or any(k in t for k in ("unauthorized", "forbidden", "invalid api key", "authentication")):
        return "auth", "CLI_AUTH_FAILED"
    if any(k in t for k in ("max_output_tokens", "output token limit", "maximum output tokens", "finish_reason\":\"length", "incomplete_details")):
        return "token_limit", "CLI_OUTPUT_TOKEN_LIMIT"
    if http_status in (400, 404, 422) and any(k in t for k in ("model", "not found", "unsupported", "eligib")):
        return "eligibility", "CLI_MODEL_ROUTE_REJECTED"
    if any(k in t for k in ("network", "econnreset", "enetworkunreachable", "etimedout", "socket", "connection reset", "connection closed", "timed out", "upstream_error")):
        return "transport", "CLI_TRANSPORT_ERROR"
    return "model_defect", "CLI_EXECUTION_FAILED"


def parse_claude_line(line: str) -> list[dict[str, Any]]:
    """Parse one JSONL line from official `claude -p --output-format stream-json --verbose`."""
    line = (line or "").strip()
    if not line:
        return []
    try:
        obj = json.loads(line)
    except ValueError:
        return []
    if not isinstance(obj, dict):
        return []
    t = obj.get("type")
    out: list[dict[str, Any]] = []

    if t == "system":
        return [{
            "type": "meta",
            "source": "cc-clone" if obj.get("runtime") == "cc-clone" else "claude-cli",
            "subtype": obj.get("subtype"),
            "model": obj.get("model"),
            "cli_version": obj.get("version") if obj.get("runtime") == "cc-clone" else obj.get("claude_code_version"),
            "session_id": obj.get("session_id"),
        }]
    if t == "stream_event":
        ev = obj.get("event") or {}
        if isinstance(ev, dict) and ev.get("type") == "content_block_delta":
            delta = ev.get("delta") or {}
            if isinstance(delta, dict) and delta.get("type") == "text_delta" and delta.get("text"):
                out.append({"type": "delta", "text": str(delta["text"])})
        return out
    if t == "assistant":
        msg = obj.get("message") or {}
        content = msg.get("content") if isinstance(msg, dict) else []
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text"):
                    out.append({"type": "text_block", "text": str(block["text"]), "message_id": msg.get("id")})
                elif block.get("type") == "tool_use":
                    inp = block.get("input")
                    detail = ""
                    if isinstance(inp, dict):
                        detail = _extract_tool_detail(inp, ("file_path", "path", "command")) or json.dumps(inp, ensure_ascii=False)[:200]
                    out.append({
                        "type": "tool",
                        "name": str(block.get("name") or "tool"),
                        "detail": detail,
                        "tool_id": block.get("id"),
                        "failed": False,
                        "status": "started",
                    })
        return out
    if t == "user":
        msg = obj.get("message") or {}
        content = msg.get("content") if isinstance(msg, dict) else []
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    failed = bool(block.get("is_error"))
                    out.append({
                        "type": "tool",
                        "name": "tool_result",
                        "detail": "",
                        "tool_id": block.get("tool_use_id"),
                        "failed": failed,
                        "status": "failed" if failed else "done",
                    })
        return out
    if t == "result":
        is_error = bool(obj.get("is_error"))
        subtype = str(obj.get("subtype") or ("error" if is_error else "success"))
        model_usage = obj.get("modelUsage") if isinstance(obj.get("modelUsage"), dict) else {}
        usage_models = sorted(str(k) for k in model_usage.keys())
        usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
        if not is_error and subtype == "success":
            out.append({
                "type": "cli_result",
                "ok": True,
                "text": str(obj.get("result") or ""),
                "subtype": subtype,
                "models": usage_models,
                "model": obj.get("model") or (usage_models[0] if usage_models else None),
                "usage": usage,
            })
        else:
            message = str(obj.get("result") or obj.get("error") or subtype)
            kind, code = classify_failure_text(message)
            out.append({
                "type": "cli_error",
                "ok": False,
                "message": message[:4000],
                "code": code,
                "failure_kind": kind,
                "subtype": subtype,
                "models": usage_models,
            })
        return out
    return out


def parse_codex_line(line: str) -> list[dict[str, Any]]:
    """Parse one JSONL line from official `codex exec --json`."""
    line = (line or "").strip()
    if not line:
        return []
    try:
        obj = json.loads(line)
    except ValueError:
        return []
    if not isinstance(obj, dict):
        return []
    t = obj.get("type")
    out: list[dict[str, Any]] = []

    if t == "thread.started":
        return [{"type": "meta", "source": "codex-cli", "thread_id": obj.get("thread_id")}]
    if t in ("item.started", "item.completed", "item.updated"):
        item = obj.get("item") or {}
        if not isinstance(item, dict):
            return []
        itype = item.get("type")
        completed = t == "item.completed"
        if itype == "agent_message" and completed and item.get("text"):
            out.append({"type": "text_block", "text": str(item["text"]), "item_id": item.get("id")})
        elif itype == "command_execution":
            status = str(item.get("status") or ("completed" if completed else "in_progress"))
            exit_code = item.get("exit_code")
            failed = status == "failed" or (exit_code is not None and exit_code != 0)
            out.append({
                "type": "tool",
                "name": "command_execution",
                "detail": str(item.get("command") or "")[:200],
                "tool_id": item.get("id"),
                "failed": bool(failed),
                "status": status,
            })
        elif itype in ("file_change", "file_changes", "patch_apply"):
            changes = item.get("changes") or []
            paths = [str(c.get("path") or c.get("file_path")) for c in changes if isinstance(c, dict) and (c.get("path") or c.get("file_path"))]
            if not paths and (item.get("path") or item.get("file_path")):
                paths = [str(item.get("path") or item.get("file_path"))]
            detail = ", ".join(paths)[:200]
            out.append({
                "type": "tool",
                "name": str(itype),
                "detail": detail,
                "tool_id": item.get("id"),
                "failed": str(item.get("status") or "") == "failed",
                "status": "done" if completed else "started",
            })
        return out
    if t == "turn.completed":
        usage = _sanitize_usage(obj.get("usage"))
        incomplete = obj.get("incomplete_details")
        if isinstance(incomplete, dict) and incomplete.get("reason") == "max_output_tokens":
            return [{
                "type": "cli_error",
                "ok": False,
                "message": "Codex stopped at the model's output token limit (max_output_tokens) before completing the turn. Try a model with a higher output budget or a shorter request.",
                "code": "CLI_OUTPUT_TOKEN_LIMIT",
                "failure_kind": "token_limit",
                "subtype": "turn.incomplete",
                "incomplete_reason": "max_output_tokens",
                "usage": usage,
                "models": [],
            }]
        return [{"type": "turn_complete", "usage": obj.get("usage") if isinstance(obj.get("usage"), dict) else {}}]
    if t in ("turn.incomplete", "response.incomplete"):
        resp = obj.get("response") if isinstance(obj.get("response"), dict) else obj
        details = resp.get("incomplete_details") if isinstance(resp.get("incomplete_details"), dict) else {}
        reason = str(details.get("reason") or obj.get("reason") or "incomplete")
        usage = _sanitize_usage(resp.get("usage") or obj.get("usage"))
        if reason == "max_output_tokens":
            msg = "Codex stopped at the model's output token limit (max_output_tokens) before finishing file writes. Try a model with a larger output limit or break the task into smaller steps."
            kind, code = "token_limit", "CLI_OUTPUT_TOKEN_LIMIT"
        elif reason == "content_filter":
            msg = "Codex stopped because the provider applied a content filter before finishing."
            kind, code = "model_defect", "CLI_CONTENT_FILTER"
        else:
            msg = f"Codex turn ended incomplete ({reason})."
            kind, code = classify_failure_text(msg)
        return [{
            "type": "cli_error",
            "ok": False,
            "message": msg[:4000],
            "code": code,
            "failure_kind": kind,
            "subtype": str(t),
            "incomplete_reason": reason,
            "usage": usage,
            "models": [],
        }]
    if t in ("turn.failed", "error"):
        err = obj.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or json.dumps(err, ensure_ascii=False))
            status = err.get("status") or err.get("status_code")
        else:
            msg = str(obj.get("message") or err or "codex exec failed")
            status = obj.get("status")
        kind, code = classify_failure_text(msg, status if isinstance(status, int) else None)
        return [{
            "type": "cli_error",
            "ok": False,
            "message": msg[:4000],
            "code": code,
            "failure_kind": kind,
            "subtype": str(t),
            "models": [],
        }]
    return out


def parse_opencode_line(line: str) -> list[dict[str, Any]]:
    try:
        obj = json.loads(line)
    except (ValueError, TypeError):
        return []
    if not isinstance(obj, dict):
        return []
    t = obj.get("type"); p = obj.get("part") or {}
    if not isinstance(p, dict):
        p = {}
    if t == "text" and p.get("text"):
        return [{"type": "delta", "text": str(p["text"])}]
    if t == "tool_use":
        state = p.get("state") or {}; inp = state.get("input") or {}
        if not isinstance(inp, dict): inp = {}
        detail = _extract_tool_detail(inp, ("path", "filePath", "command"))
        status = str(state.get("status") or "started")
        return [{"type": "tool", "name": str(p.get("tool") or "tool"), "detail": detail,
                 "tool_id": p.get("id") or p.get("partID"), "failed": status in ("error", "failed"),
                 "status": "failed" if status in ("error", "failed") else "done" if status == "completed" else "started"}]
    if t == "step_finish" and p.get("reason") == "stop":
        return [{"type": "turn_complete", "usage": p.get("tokens") or {}}]
    if t == "error" or (t == "step_finish" and p.get("reason") in ("error", "length", "content-filter")):
        msg = str(obj.get("error") or p.get("reason") or "OpenCode did not complete.")
        kind, code = classify_failure_text(msg)
        return [{"type": "cli_error", "message": msg[:4000], "failure_kind": kind, "code": code, "ok": False}]
    return []


def parse_antigravity_line(line: str) -> list[dict[str, Any]]:
    try:
        obj = json.loads(line)
    except (ValueError, TypeError):
        return []
    if not isinstance(obj, dict):
        return []
    event = obj.get("event")
    if event == "init":
        init = obj.get("init") or {}
        return [{"type": "meta", "source": "antigravity-cli", "model": init.get("model"),
                 "session_id": obj.get("conversation_id")}]
    if event == "step_update":
        step = obj.get("step_update") or {}
        out = []
        if step.get("step_type") == "agent_response" and step.get("text_delta"):
            out.append({"type": "delta", "text": str(step["text_delta"])})
        if step.get("step_type") == "tool":
            info = step.get("tool_info") or {}; args = info.get("parameters") or {}
            if not isinstance(args, dict): args = {}
            state = str(step.get("state") or "")
            out.append({"type": "tool", "name": str(step.get("tool_name") or info.get("name") or "tool"),
                "detail": _extract_tool_detail(args, ("Path", "CommandLine", "Command", "TargetFile")),
                "tool_id": str(step.get("step_index")), "failed": state == "ERROR",
                "status": "failed" if state == "ERROR" else "done" if state == "DONE" else "started"})
        return out
    if event == "result":
        res = obj.get("result") or {}
        if res.get("status") == "SUCCESS" and not res.get("error"):
            return [{"type": "cli_result", "ok": True, "text": str(res.get("response") or ""), "usage": res.get("usage") or {}}]
        msg = str(res.get("error") or res.get("finished_reason") or "Antigravity did not complete.")
        kind, code = classify_failure_text(msg)
        return [{"type": "cli_error", "ok": False, "message": msg[:4000], "failure_kind": kind, "code": code}]
    return []


def normalize_cli_events(engine: str, events: list[dict[str, Any]], *, model_requested: str, returncode: int | None) -> dict[str, Any]:
    """Collapse parsed per-line events into a single job-round outcome.

    Deduplicates full assistant `text_block` items against streamed partial `delta` text so
    orchestrator `live_text` never doubles content.
    """
    live_text = ""
    unconfirmed_stream = ""
    tools: list[dict[str, Any]] = []
    tool_index: dict[str, dict[str, Any]] = {}
    meta: dict[str, Any] = {}
    cli_result: dict[str, Any] | None = None
    cli_error: dict[str, Any] | None = None
    saw_turn_complete = False
    emitted: list[dict[str, Any]] = []

    for ev in events:
        et = ev.get("type")
        if et == "meta":
            meta.update({k: v for k, v in ev.items() if v is not None})
            emitted.append(ev)
        elif et == "delta":
            text = str(ev.get("text") or "")
            live_text += text
            unconfirmed_stream += text
            emitted.append(ev)
        elif et == "text_block":
            text = str(ev.get("text") or "")
            # Emit only suffix not already streamed via stream_event partial deltas.
            remaining = text
            if unconfirmed_stream:
                if text.startswith(unconfirmed_stream):
                    remaining = text[len(unconfirmed_stream):]
                else:
                    remaining = ""
            if remaining:
                live_text += remaining
                emitted.append({"type": "delta", "text": remaining})
            unconfirmed_stream = ""
        elif et == "tool":
            tid = str(ev.get("tool_id") or "")
            if tid and tid in tool_index:
                prev = tool_index[tid]
                if prev.get("status") in ("started", "in_progress") and ev.get("status") in ("done", "completed", "failed"):
                    prev["status"] = ev["status"]
                    if ev.get("failed"):
                        prev["failed"] = True
                    continue
            tools.append(dict(ev))
            if tid:
                tool_index[tid] = tools[-1]
            if ev.get("status") != "done":
                emitted.append(ev)
        elif et == "cli_result":
            cli_result = ev
            if ev.get("text") and not live_text:
                live_text = str(ev["text"])
                emitted.append({"type": "delta", "text": str(ev["text"])})
        elif et == "cli_error":
            cli_error = ev
            emitted.append({"type": "error", "message": ev.get("message"), "failure_kind": ev.get("failure_kind"), "code": ev.get("code")})
        elif et == "turn_complete":
            saw_turn_complete = True
            meta["usage"] = ev.get("usage") or {}

    models_used = cli_result.get("models") if cli_result else []
    served_model = (cli_result.get("model") if cli_result else None) or (models_used[0] if models_used else model_requested)

    if cli_error is None and (engine not in ("opencode", "antigravity") or returncode == 0) and (cli_result is not None or (engine in ("codex", "opencode") and returncode == 0 and saw_turn_complete)):
        if engine == "codex" and cli_result is None and not live_text.strip() and not tools:
            return {
                "ok": False,
                "message": "Codex exited cleanly after turn.completed without producing any message or tool activity (possible empty/truncated upstream response).",
                "failure_kind": "token_limit",
                "code": "CLI_EMPTY_TURN",
                "text_so_far": live_text,
                "tools": tools,
                "served_model": None,
                "cli_version": meta.get("cli_version"),
            }
        return {
            "ok": True,
            "text": (cli_result.get("text") if cli_result and cli_result.get("text") else live_text),
            "live_text": live_text,
            "tools": tools,
            "served_model": served_model,
            "models_used": models_used or [served_model],
            "cli_version": meta.get("cli_version"),
            "usage": (cli_result.get("usage") if cli_result else meta.get("usage")) or {},
        }

    if cli_error is not None:
        message = str(cli_error.get("message") or "CLI execution failed.")
        kind = str(cli_error.get("failure_kind") or "model_defect")
        code = str(cli_error.get("code") or "CLI_EXECUTION_FAILED")
    elif returncode == 0:
        message = "CLI exited with code 0 without producing a completion result event."
        kind, code = "model_defect", "CLI_NO_RESULT_EVENT"
    else:
        message = f"Official CLI process exited with code {returncode} before returning a result."
        kind, code = classify_failure_text(message, None)
        kind = "transport" if kind == "model_defect" and returncode not in (1,) else kind
        code = "CLI_EXIT_NONZERO" if kind == "transport" else code

    err_out: dict[str, Any] = {
        "ok": False,
        "message": message,
        "failure_kind": kind,
        "code": code,
        "text_so_far": live_text,
        "tools": tools,
        "served_model": served_model if cli_error and cli_error.get("models") else None,
        "cli_version": meta.get("cli_version"),
    }
    if cli_error:
        if cli_error.get("incomplete_reason"):
            err_out["incomplete_reason"] = str(cli_error["incomplete_reason"])[:64]
        sanitized_usage = _sanitize_usage(cli_error.get("usage") or meta.get("usage"))
        if sanitized_usage:
            err_out["usage"] = sanitized_usage
    return err_out
