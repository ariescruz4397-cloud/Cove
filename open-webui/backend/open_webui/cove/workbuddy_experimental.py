"""Optional, disabled-by-default experimental WorkBuddy Code CLI test adapter.

Pure standard library. Uses ONLY official documented headless flags from:
https://www.workbuddy.ai/docs/cli/headless

Security & policy invariants:
- DISABLED BY DEFAULT: not wired into HTTP routers or COVE_ENGINES. Requires explicit
  ``COVE_ENABLE_WORKBUDDY_TEST=true`` opt-in and caller authorization.
- NEVER accesses another OS user's credentials, tokens, or service files, and NEVER
  relays a WorkBuddy consumer account as an OpenAI-compatible API to other engines.
- KIMI PINNING REQUIRED: refuses auto/default/non-Kimi model identifiers and never
  falls back to another model if Kimi is unavailable or free credits run out.
- Mock/synthetic responses only during adapter development; no live calls performed here.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

try:
    from .cli_spec import (
        classify_failure_text,
        normalize_cli_events,
        parse_claude_line,
    )
except ImportError:
    from cli_spec import (  # type: ignore
        classify_failure_text,
        normalize_cli_events,
        parse_claude_line,
    )

WORKBUDDY_DOCS_URL = "https://www.workbuddy.ai/docs/cli/headless"
WORKBUDDY_ENGINE_ID = "workbuddy-test"
WORKBUDDY_ENV_OPT_IN = "COVE_ENABLE_WORKBUDDY_TEST"
_SAFE_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._/:@-]{2,160}$")


def is_workbuddy_test_enabled() -> bool:
    """Strictly disabled by default; requires explicit opt-in."""
    return os.environ.get(WORKBUDDY_ENV_OPT_IN, "").strip().lower() == "true"


def validate_kimi_model_pin(model_id: str) -> str:
    """Enforce an explicit, non-empty Kimi model identifier (no auto-routing or aliases)."""
    cleaned = (model_id or "").strip()
    if not cleaned or not _SAFE_MODEL_ID_RE.fullmatch(cleaned):
        raise ValueError("Provide an exact, officially listed WorkBuddy Kimi model identifier.")
    low = cleaned.casefold()
    if low in {"auto", "default", "sonnet", "opus", "haiku", "kimi"}:
        raise ValueError(
            f"Refusing ambiguous alias '{cleaned}'. Pin the exact Kimi model ID returned by WorkBuddy."
        )
    if "kimi" not in low:
        raise ValueError(
            f"Model '{cleaned}' is not a Kimi model. WorkBuddy test requires pinning Kimi with no fallback."
        )
    return cleaned


def build_workbuddy_argv(
    *,
    cli_bin: str,
    pinned_model: str,
    prompt: str,
    help_text: str | None = None,
) -> list[str]:
    """Build restrictive shell=False argv using official WorkBuddy headless flags only."""
    model = validate_kimi_model_pin(pinned_model)
    if not (prompt or "").strip():
        raise ValueError("Prompt must not be empty.")
    argv = [
        cli_bin,
        "--print",
        "--model",
        model,
        "--output-format",
        "stream-json",
        "--permission-mode",
        "acceptEdits",
        "--allowedTools",
        "Read,Write,Edit,Glob,Grep,Bash",
        "--disallowedTools",
        "WebSearch,WebFetch,mcp__*",
    ]
    help_known = help_text is not None

    def has(flag: str) -> bool:
        return flag in help_text if help_known else True

    if has("--include-partial-messages"):
        argv.append("--include-partial-messages")
    if has("--no-session-persistence"):
        argv.append("--no-session-persistence")
    argv.append(prompt)
    return argv


def parse_workbuddy_line(line: str) -> list[dict[str, Any]]:
    """Parse one NDJSON line from ``codebuddy --print --output-format stream-json``.

    Handles WorkBuddy-specific ``usage_update`` (credit/token snapshots) and
    ``model_calls`` metadata while reusing Cove's stream-json event parser for
    text deltas, tool_use/tool_result, init metadata, and terminal results.
    """
    raw = (line or "").strip()
    if not raw:
        return []
    try:
        obj = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(obj, dict):
        return []

    ev_type = obj.get("type")
    if ev_type == "usage_update":
        return [{
            "type": "usage_update",
            "subtype": str(obj.get("subtype") or "snapshot"),
            "usage": obj.get("usage") if isinstance(obj.get("usage"), dict) else {},
            "credits": obj.get("credits") if isinstance(obj.get("credits"), (int, float, dict)) else None,
            "model": obj.get("model"),
        }]
    if ev_type == "model_calls":
        return [{
            "type": "meta",
            "source": "workbuddy-cli",
            "model_calls": obj.get("model_calls") or obj.get("calls") or [],
        }]

    parsed = parse_claude_line(raw)
    for item in parsed:
        if item.get("type") == "meta":
            item["source"] = "workbuddy-cli"
    return parsed


def normalize_workbuddy_events(
    events: list[dict[str, Any]],
    *,
    pinned_model: str,
    returncode: int | None,
) -> dict[str, Any]:
    """Normalize WorkBuddy events with strict pinned-Kimi verification and credit accounting."""
    model = validate_kimi_model_pin(pinned_model)
    usage_updates = [ev for ev in events if ev.get("type") == "usage_update"]
    filtered = [ev for ev in events if ev.get("type") != "usage_update"]
    outcome = normalize_cli_events("claude", filtered, model_requested=model, returncode=returncode)
    outcome["engine"] = WORKBUDDY_ENGINE_ID
    outcome["usage_updates"] = usage_updates
    outcome["executionMode"] = "workbuddy-optional-test"
    outcome["pinned_model"] = model

    if outcome.get("ok"):
        served = str(outcome.get("served_model") or "").strip()
        # Fail closed if the CLI reports a different concrete model than the pinned Kimi ID.
        if served and served != model and "kimi" not in served.casefold():
            return {
                "ok": False,
                "engine": WORKBUDDY_ENGINE_ID,
                "pinned_model": model,
                "served_model": served,
                "failure_kind": "eligibility",
                "code": "WORKBUDDY_MODEL_SUBSTITUTED",
                "message": f"WorkBuddy reported model '{served}' instead of pinned Kimi model '{model}'. Stopped (no fallback).",
                "usage_updates": usage_updates,
                "tools": outcome.get("tools") or [],
            }
        # Surface explicit model mismatch warning if a different Kimi revision was served.
        outcome["model_exact_match"] = (not served) or (served == model)
    else:
        kind, code = classify_failure_text(str(outcome.get("message") or ""))
        if kind == "quota":
            outcome["failure_kind"] = "quota"
            outcome["code"] = code
    return outcome


def workbuddy_readiness_summary() -> dict[str, Any]:
    """Honest status report for Cove Settings/docs without touching restricted user state."""
    enabled = is_workbuddy_test_enabled()
    return {
        "engine": WORKBUDDY_ENGINE_ID,
        "optional": True,
        "testOnly": True,
        "enabled": enabled,
        "available": False,  # Never claim ready without authorized sign-in and pinned Kimi check.
        "docsUrl": WORKBUDDY_DOCS_URL,
        "modelRequirement": "Exact officially available Kimi model ID pinned; no auto-fallback.",
        "authRequired": (
            "Separate authorized WorkBuddy account sign-in or CODEBUDDY_API_KEY inside the "
            "restricted WorkBuddy service account only (never read by antigravity-dev)."
        ),
        "reason": (
            "Disabled by default (set COVE_ENABLE_WORKBUDDY_TEST=true only after Aries/Dot "
            "completes authorized sign-in, confirms exact Kimi model ID, and verifies free credits)."
        ),
    }
