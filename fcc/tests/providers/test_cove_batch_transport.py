"""Exercise the real FCC input adapters with only a synthetic local HTTP transport."""
from unittest.mock import patch
import pytest

from free_claude_code.application.errors import InvalidRequestError
from free_claude_code.core.chat_completions.request import ChatRequest
from free_claude_code.core.failures import ExecutionFailure
from free_claude_code.core.openai_responses import OpenAIResponsesRequest
from free_claude_code.providers.openai_chat.profiles import OPENAI_CHAT_PROFILES
from free_claude_code.providers.openai_chat import transport as module
from tests.provider_calls import provider_call
from tests.providers.chat_support import make_chat_transport
from tests.providers.gemini_support import gemini_request
from tests.providers.request_factory import make_messages_request
from tests.providers.responses_support import responses_client


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["clod", "modelscope"])
@pytest.mark.parametrize("wire", ["messages", "responses", "chat", "gemini"])
async def test_unverified_request_never_opens_stream(provider, wire):
    ref = "clod/test" if provider == "clod" else "zai-org/GLM-5.1"
    request = {
        "chat": lambda: ChatRequest.model_validate(
            {"model": ref, "messages": [{"role": "user", "content": "fixture"}]}),
        "messages": lambda: make_messages_request(ref),
        "responses": lambda: OpenAIResponsesRequest(model=ref, input="hello"),
        "gemini": lambda: gemini_request(model=ref),
    }[wire]()
    sent = []

    def reject(request):
        sent.append(True)
        raise AssertionError("Unverified provider reached HTTP")

    async with responses_client(reject) as client:
        transport = make_chat_transport(client, profile=OPENAI_CHAT_PROFILES[provider])
        stream = getattr(transport, "stream_" + wire)(request, provider_call(ref))
        with patch.object(module, "restrict_clod_chat", wraps=module.restrict_clod_chat) as check:
            with pytest.raises((ExecutionFailure, InvalidRequestError)):
                async for _ in stream:
                    pass
            assert not sent
            if provider == "clod":
                check.assert_called_once()
                assert check.call_args.args[0]["model"] == ref
            else:
                check.assert_not_called()
