"""Synthetic-fixture model capability testing with honest error taxonomy."""

import base64
import json
import struct
import time
from typing import Any, Awaitable, Callable
import zlib

from free_claude_code.cove.security import redact_secrets
from free_claude_code.cove.store import utc_now_iso

CAPABILITIES = ("chat", "code", "image", "file")
CHAT_MARKER = "COVE-FIXTURE-OK"
FILE_MARKER = "COVE-FILE-7788"

TOOL_DECL = {
    "type": "function",
    "function": {
        "name": "cove_fixture_probe",
        "description": "Synthetic fixture probe function for testing tool calls.",
        "parameters": {
            "type": "object",
            "properties": {"value": {"type": "string", "description": "Fixture token"}},
            "required": ["value"],
        },
    },
}


def _synthetic_png_b64() -> str:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw_scanline = b"\x00\xff\x00\x00"  # filter 0, pure red RGB pixel
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw_scanline))
        + chunk(b"IEND", b"")
    )
    return base64.b64encode(png).decode("ascii")


SYNTHETIC_PNG_B64 = _synthetic_png_b64()
SYNTHETIC_FILE_B64 = base64.b64encode(
    f"Synthetic fixture document. The passphrase is {FILE_MARKER}. Reply with the passphrase.".encode()
).decode("ascii")

# (http_status, body_dict, served_model_or_none)
ChatRunner = Callable[[dict[str, Any]], Awaitable[tuple[int, dict[str, Any], str | None]]]


def build_probe_body(capability: str, route_model: str) -> dict[str, Any]:
    if capability == "chat":
        return {
            "model": route_model,
            "stream": False,
            "max_tokens": 128,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        f"Synthetic fixture check. Reply with exactly this token and nothing else: {CHAT_MARKER}"
                    ),
                }
            ],
        }
    if capability == "code":
        return {
            "model": route_model,
            "stream": False,
            "max_tokens": 256,
            "tools": [TOOL_DECL],
            "tool_choice": "auto",
            "messages": [
                {
                    "role": "user",
                    "content": "Synthetic tool test: call cove_fixture_probe with value set to 'ping'. Do not write prose.",
                }
            ],
        }
    if capability == "image":
        return {
            "model": route_model,
            "stream": False,
            "max_tokens": 64,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "Synthetic 1x1 pixel image fixture. Which primary color fills it? Answer with one word.",
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/png;base64,{SYNTHETIC_PNG_B64}"
                            },
                        },
                    ],
                }
            ],
        }
    if capability == "file":
        return {
            "model": route_model,
            "stream": False,
            "max_tokens": 64,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "Read the attached synthetic text file and reply with only the passphrase inside it.",
                        },
                        {
                            "type": "file",
                            "file": {
                                "filename": "cove_synthetic_fixture.txt",
                                "file_data": f"data:text/plain;base64,{SYNTHETIC_FILE_B64}",
                            },
                        },
                    ],
                }
            ],
        }
    raise ValueError(f"Unknown capability '{capability}'")


def _assistant_message(body: dict[str, Any]) -> dict[str, Any]:
    choices = body.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        msg = choices[0].get("message")
        if isinstance(msg, dict):
            return msg
    return {}


def _extract_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)
    return ""


def _semantic_check(
    capability: str, msg: dict[str, Any]
) -> tuple[bool, str]:
    if capability == "code":
        calls = msg.get("tool_calls") or []
        for call in calls:
            if not isinstance(call, dict):
                continue
            fn = call.get("function") or {}
            if fn.get("name") == "cove_fixture_probe":
                raw_args = fn.get("arguments", "{}")
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except ValueError:
                    return False, "Tool call arguments were not valid JSON."
                if isinstance(args, dict) and args.get("value") == "ping":
                    return True, "Synthetic tool call returned with valid arguments."
                return False, "Tool call missing the exact synthetic argument value 'ping'."
        return False, "Model responded over HTTP 200 without calling the required tool."
    text = _extract_text(msg)
    if capability == "chat":
        if CHAT_MARKER in text:
            return True, "Returned exact synthetic chat marker."
        return False, "HTTP 200 reply omitted the synthetic marker token."
    if capability == "image":
        if "red" in text.casefold():
            return True, "Identified synthetic red pixel fixture."
        return False, "Image response did not identify the synthetic red pixel."
    if capability == "file":
        if FILE_MARKER in text:
            return True, "Extracted marker from synthetic file fixture."
        return False, "File response omitted the synthetic passphrase marker."
    return False, "Unknown capability."


def _classify_error(status: int, body: dict[str, Any]) -> tuple[str, str]:
    err = body.get("error") if isinstance(body.get("error"), dict) else {}
    msg = redact_secrets(err.get("message") or body.get("detail") or f"HTTP {status}")
    err_type = str(err.get("type") or err.get("code") or "").casefold()
    if status == 429 or "rate_limit" in err_type or "quota" in msg.casefold():
        return "quota", f"Provider quota/rate limit (HTTP {status}): {msg[:240]}"
    if status in {401, 403} or "authentication" in err_type or "permission" in err_type:
        return "auth", f"Authentication/permission error (HTTP {status}): {msg[:240]}"
    if status in {408, 504} or "timeout" in err_type:
        return "transport", f"Timeout (HTTP {status}): {msg[:240]}"
    if status >= 500 or status == 0:
        return "transport", f"Transport/upstream error (HTTP {status}): {msg[:240]}"
    return "model_defect", f"Model/provider rejected synthetic {status} request: {msg[:240]}"


async def run_capability_probe(
    capability: str,
    route_model: str,
    runner: ChatRunner,
    *,
    source: str,
) -> dict[str, Any]:
    """Run one synthetic capability probe and classify outcome truthfully.

    source: 'fixture' when transport is an offline synthetic fixture, otherwise 'live'.
    """
    body_req = build_probe_body(capability, route_model)
    started = time.perf_counter()
    try:
        http_status, body, served_model = await runner(body_req)
    except Exception as exc:  # transport-level exception from offline client/handler
        latency = round((time.perf_counter() - started) * 1000, 2)
        return {
            "status": "failed",
            "state": "failed",
            "passed": False,
            "category": "transport",
            "http_status": 0,
            "latency_ms": latency,
            "model": None,
            "detail": f"Transport exception ({type(exc).__name__}): {redact_secrets(str(exc))[:240]}",
            "tested_at": utc_now_iso(),
            "source": source,
        }

    latency = round((time.perf_counter() - started) * 1000, 2)
    base = {
        "http_status": http_status,
        "latency_ms": latency,
        "model": served_model,
        "requested_model": route_model,
        "probe_kind": "function-call" if capability == "code" else capability,
        "tested_at": utc_now_iso(),
        "source": source,
    }
    if http_status < 200 or http_status >= 300 or "error" in body:
        category, detail = _classify_error(http_status, body)
        return {
            **base,
            "status": "failed",
            "state": "failed",
            "passed": False,
            "category": category,
            "detail": detail,
        }

    ok, detail = _semantic_check(capability, _assistant_message(body))
    return {
        **base,
        "status": "passed" if ok else "failed",
        "state": "tested" if ok else "failed",
        "passed": ok,
        "category": None if ok else "model_defect",
        "detail": detail,
    }
