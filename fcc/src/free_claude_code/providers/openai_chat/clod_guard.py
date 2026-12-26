"""CLoD sandbox text request restrictions.

The provider-enforced $0 sandbox and owner no-billing confirmation are the
hard cost boundary. This deliberately conservative byte bound is NOT a token
count or a substitute for that credential. It avoids sending oversized text,
images, built-in paid tools, or arbitrary extra options.
"""
import json
from free_claude_code.application.errors import InvalidRequestError

def restrict_clod_chat(body):
    def blocked(reason):
        raise InvalidRequestError("CLoD free sandbox: " + reason)
    if not isinstance(body, dict):
        blocked("invalid request")
    allowed = {"model", "messages", "tools", "tool_choice", "parallel_tool_calls",
               "max_tokens", "max_completion_tokens", "temperature", "top_p",
               "stream", "stream_options", "stop", "n", "frequency_penalty",
               "presence_penalty", "seed", "response_format"}
    if any(k not in allowed for k in body):
        blocked("unsupported request option; no paid tools, media or overrides")
    model = body.get("model")
    if not isinstance(model, str) or not model.startswith("clod/"):
        blocked("official CLoD model required")
    if body.get("n", 1) != 1:
        blocked("one completion only")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        blocked("text messages required")
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {"system","user","assistant","tool","developer"}:
            blocked("unsupported message")
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            if not isinstance(content, list) or not all(isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str) for part in content):
                blocked("text only; no image/audio/file input")
    tools = body.get("tools", [])
    if not isinstance(tools, list) or any(not isinstance(t, dict) or t.get("type") != "function" for t in tools):
        blocked("only local function tools are accepted")
    try:
        serialized = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        blocked("unsupported request data")
    if len(serialized) > 7000:
        blocked("request too large for conservative free text allowance")
    limits = []
    for field in ("max_tokens", "max_completion_tokens"):
        if body.get(field) is not None:
            value = body[field]
            if type(value) is not int or value <= 0:
                blocked("invalid output limit")
            limits.append(value)
    result = dict(body)
    result.pop("max_completion_tokens", None)
    result["max_tokens"] = min(2000, *limits) if limits else 2000
    result["n"] = 1
    return result
