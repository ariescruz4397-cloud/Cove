"""CLoD sandbox text request restrictions.

The provider-enforced $0 sandbox and owner no-billing confirmation are the
hard cost boundary. This deliberately conservative byte bound is NOT a token
count or a substitute for that credential. It avoids sending oversized text,
images, built-in paid tools, or arbitrary extra options.
"""
import json
import re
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
    if not isinstance(model, str) or not re.fullmatch(r"clod/[A-Za-z0-9][A-Za-z0-9_.-]{0,149}", model):
        blocked("official CLoD model required")
    if type(body.get("n", 1)) is not int or body.get("n", 1) != 1:
        blocked("one completion only")
    options = body.get("stream_options", {})
    if not isinstance(options, dict) or set(options) - {"include_usage"} or type(options.get("include_usage", False)) is not bool:
        blocked("unsupported stream option")
    choice = body.get("tool_choice", "auto")
    if isinstance(choice, dict):
        if choice.get("type") != "function" or set(choice) != {"type", "function"} or not isinstance(choice.get("function"), dict):
            blocked("only function tool selection is allowed")
    elif choice not in ("auto", "none", "required"):
        blocked("unsupported tool choice")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        blocked("text messages required")
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ("system","user","assistant","tool","developer"):
            blocked("unsupported message")
        if set(message) - {"role","name","content","tool_calls","tool_call_id"}:
            blocked("unsupported message field")
        calls = message.get("tool_calls", [])
        if not isinstance(calls, list) or any(
            not isinstance(call, dict) or call.get("type") != "function"
            or set(call) - {"id","type","function"} or not isinstance(call.get("function"), dict)
            for call in calls
        ):
            blocked("only local function history is supported")
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            if not isinstance(content, list) or not content or not all(isinstance(part, dict) and set(part) == {"type","text"} and part.get("type") == "text" and isinstance(part.get("text"), str) for part in content):
                blocked("text only; no image/audio/file input")
    tools = body.get("tools", [])
    if not isinstance(tools, list) or any(not isinstance(t, dict) or t.get("type") != "function" or set(t) != {"type","function"} or not isinstance(t.get("function"),dict) for t in tools):
        blocked("only local function tools are accepted")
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
    # Include SDK streaming and every forced field when sizing the request.
    try:
        serialized = json.dumps({**result, "stream": True}, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        blocked("unsupported request data")
    if len(serialized) > 7000:
        blocked("request too large for conservative free text allowance")
    return result
