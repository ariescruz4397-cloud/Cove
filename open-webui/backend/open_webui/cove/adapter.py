"""Server-to-server private adapter from Open WebUI to the real FCC gateway.

All FCC traffic goes over loopback HTTP using a real ``httpx.AsyncClient``.
Tests can pass ``transport=httpx.ASGITransport(app=fcc_app)`` to run fully
offline with private ASGI clients and zero sockets. Tokens are never logged or
included in browser-facing errors.
"""

from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import httpx

from .config import cove_admin_token, cove_fcc_base_url, cove_fcc_proxy_token, is_loopback_url

_TOKEN_RE = re.compile(r'\b(sk-[A-Za-z0-9_-]{6,}|AIza[A-Za-z0-9_-]{6,})\b')


def redact_text(text: str, secrets: tuple[str, ...] = ()) -> str:
    cleaned = text
    for secret in secrets:
        if secret and len(secret) >= 4:
            cleaned = cleaned.replace(secret, '[REDACTED]')
    cleaned = re.sub(r'(?i)(bearer\s+)[^\s"\']+', r'\1[REDACTED]', cleaned)
    return _TOKEN_RE.sub('[REDACTED]', cleaned)


class FccAdapterError(Exception):
    def __init__(self, status_code: int, code: str, message: str, payload: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.payload = payload


def _parse_error(response: httpx.Response, secrets: tuple[str, ...]) -> FccAdapterError:
    try:
        body = response.json()
    except Exception:
        body = None
    code = ''
    message = ''
    if isinstance(body, dict):
        detail = body.get('detail')
        err = body.get('error')
        if isinstance(detail, dict):
            code = str(detail.get('code') or '')
            message = str(detail.get('message') or detail)
        elif isinstance(detail, str):
            message = detail
            if isinstance(detail, str) and body.get('code'):
                code = str(body.get('code'))
        elif isinstance(err, dict):
            message = str(err.get('message') or '')
            code = str(err.get('code') or err.get('type') or '')
        elif isinstance(err, str):
            message = err
            code = str(body.get('code') or '')
        if not message and body.get('message'):
            message = str(body['message'])
        if not code and body.get('code'):
            code = str(body['code'])
    elif isinstance(body, list):
        message = 'FCC request validation failed.'
    if not message:
        message = f'FCC returned HTTP {response.status_code}.'
    message = redact_text(message, secrets)[:1200]
    return FccAdapterError(response.status_code, code or f'HTTP_{response.status_code}', message, body)


class FccPrivateAdapter:
    """Explicit private adapter to a loopback FCC instance."""

    def __init__(
        self,
        base_url: str | None = None,
        proxy_token: str | None = None,
        admin_token: str | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 90.0,
    ) -> None:
        self.base_url = (base_url if base_url is not None else cove_fcc_base_url()).rstrip('/')
        if not is_loopback_url(self.base_url):
            # Hard refusal: never send FCC gateway/admin tokens to a non-loopback host.
            raise ValueError('Cove FCC base URL must be loopback (127.0.0.1, localhost or [::1]).')
        self.proxy_token = proxy_token if proxy_token is not None else cove_fcc_proxy_token()
        self.admin_token = admin_token if admin_token is not None else cove_admin_token()
        self._secrets = tuple(t for t in (self.proxy_token, self.admin_token) if t)
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            transport=transport,
            timeout=httpx.Timeout(timeout, connect=5.0),
            trust_env=False,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _headers(self, *, admin: bool = False, engine: str | None = None) -> dict[str, str]:
        token = self.admin_token if admin else self.proxy_token
        headers = {'Accept': 'application/json'}
        if token:
            headers['Authorization'] = f'Bearer {token}'
        if engine:
            headers['X-Cove-Engine'] = engine
        return headers

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        admin: bool = False,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        headers = self._headers(admin=admin)
        try:
            resp = await self._client.request(
                method,
                path,
                params=params,
                json=body,
                headers=headers,
                timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
            )
        except httpx.HTTPError as exc:
            raise FccAdapterError(
                503,
                'FCC_UNREACHABLE',
                f'Cove Router (FCC) is not reachable at loopback ({type(exc).__name__}). Start the local FCC gateway first.',
            ) from None
        if resp.status_code >= 400:
            raise _parse_error(resp, self._secrets)
        try:
            data = resp.json()
        except ValueError:
            raise FccAdapterError(502, 'FCC_BAD_JSON', 'FCC returned a non-JSON response.') from None
        return data if isinstance(data, dict) else {'data': data}

    # ----- Admin surfaces (FCC bearer admin token kept server-side) -----

    async def admin_status(self) -> dict[str, Any]:
        return await self.request_json('GET', '/cove/admin/status', admin=True)

    async def list_providers(self) -> dict[str, Any]:
        return await self.request_json('GET', '/cove/admin/providers', admin=True)

    async def connect_provider(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self.request_json('POST', '/cove/admin/providers/connect', admin=True, body=body, timeout=60)

    async def disconnect_provider(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self.request_json('POST', '/cove/admin/providers/disconnect', admin=True, body=body, timeout=60)

    async def reconnect_provider(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self.request_json('POST', '/cove/admin/providers/reconnect', admin=True, body=body, timeout=60)

    async def delete_provider(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self.request_json('POST', '/cove/admin/providers/delete', admin=True, body=body, timeout=60)

    async def routing(self) -> dict[str, Any]:
        return await self.request_json('GET', '/cove/admin/routing', admin=True)

    async def routing_catalog(self, connection: str, search: str = '') -> dict[str, Any]:
        return await self.request_json(
            'GET',
            '/cove/admin/routing/catalog',
            admin=True,
            params={'connection': connection, 'search': search},
        )

    async def save_combo(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self.request_json('POST', '/cove/admin/routing/combos', admin=True, body=body)

    async def delete_combo(self, combo_id: str) -> dict[str, Any]:
        return await self.request_json('DELETE', f'/cove/admin/routing/combos/{combo_id}', admin=True)

    async def add_catalog_model(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self.request_json('POST', '/cove/admin/routing/catalog/add', admin=True, body=body)

    async def subscription_status(self) -> dict[str,Any]:
        return await self.request_json('GET','/cove/admin/subscription',admin=True)

    async def subscription_action(self, action: str) -> dict[str,Any]:
        if action not in ('connect','cancel','disconnect'): raise ValueError('Unsupported action')
        return await self.request_json('POST','/cove/admin/subscription/'+action,admin=True,body={},timeout=30)

    async def save_quota_snapshot(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self.request_json('POST','/cove/admin/quotas/snapshot',admin=True,body=body)

    async def quotas(self, refresh: bool = False) -> dict[str, Any]:
        if refresh:
            return await self.request_json('POST', '/cove/admin/quotas/refresh', admin=True, timeout=30)
        return await self.request_json('GET', '/cove/admin/quotas', admin=True)

    async def run_test(self, body: dict[str, Any], *, wait: bool = False) -> dict[str, Any]:
        return await self.request_json(
            'POST',
            '/cove/admin/testing/run',
            admin=True,
            params={'wait': 'true' if wait else 'false'},
            body=body,
            timeout=240 if wait else 30,
        )

    async def activity(self) -> dict[str, Any]:
        return await self.request_json('GET', '/cove/admin/activity', admin=True)

    async def validate_route(self, engine: str, model: str) -> dict[str, Any]:
        return await self.request_json(
            'POST',
            '/cove/admin/routing/validate',
            admin=True,
            body={'engine': engine, 'model': model},
        )

    async def plan_code_route(self, engine: str, model: str) -> dict[str, Any]:
        return await self.request_json(
            'POST', '/cove/admin/routing/validate', admin=True,
            body={'engine': engine, 'model': model, 'plan': True},
        )

    # ----- Gateway surfaces (loopback free-only gateway) -----

    async def models(self) -> dict[str, Any]:
        return await self.request_json('GET', '/cove/v1/models')

    async def chat_completions(
        self, body: dict[str, Any], *, engine: str = 'chat', timeout: float = 180.0
    ) -> tuple[dict[str, Any], str | None]:
        headers = self._headers(engine=engine)
        try:
            resp = await self._client.post(
                '/cove/v1/chat/completions', json=body, headers=headers, timeout=timeout
            )
        except httpx.HTTPError as exc:
            raise FccAdapterError(503, 'FCC_UNREACHABLE', f'FCC chat request failed ({type(exc).__name__}).') from None
        if resp.status_code >= 400:
            raise _parse_error(resp, self._secrets)
        served = resp.headers.get('x-cove-served-model')
        try:
            data = resp.json()
        except ValueError:
            raise FccAdapterError(502, 'FCC_BAD_JSON', 'FCC chat returned non-JSON body.') from None
        return (data if isinstance(data, dict) else {}), served

    @asynccontextmanager
    async def chat_stream(
        self, body: dict[str, Any], *, engine: str = 'chat', timeout: float = 180.0
    ) -> AsyncIterator[httpx.Response]:
        headers = {**self._headers(engine=engine), 'Accept': 'text/event-stream'}
        async with self._client.stream(
            'POST', '/cove/v1/chat/completions', json=body, headers=headers, timeout=timeout
        ) as resp:
            if resp.status_code >= 400:
                raw = await resp.aread()
                fake_resp = httpx.Response(resp.status_code, content=raw)
                raise _parse_error(fake_resp, self._secrets)
            yield resp

    async def messages_call(self, body: dict[str, Any], *, timeout: float = 180.0) -> tuple[dict[str, Any], str | None]:
        headers = self._headers(engine='claude')
        try:
            resp = await self._client.post('/cove/v1/messages', json=body, headers=headers, timeout=timeout)
        except httpx.HTTPError as exc:
            raise FccAdapterError(503, 'FCC_UNREACHABLE', f'FCC messages request failed ({type(exc).__name__}).') from None
        if resp.status_code >= 400:
            raise _parse_error(resp, self._secrets)
        return resp.json(), resp.headers.get('x-cove-served-model')

    @asynccontextmanager
    async def responses_stream(
        self, body: dict[str, Any], *, timeout: float = 180.0
    ) -> AsyncIterator[httpx.Response]:
        headers = {**self._headers(engine='codex'), 'Accept': 'text/event-stream'}
        async with self._client.stream(
            'POST', '/cove/v1/responses', json={**body, 'stream': True}, headers=headers, timeout=timeout
        ) as resp:
            if resp.status_code >= 400:
                raw = await resp.aread()
                raise _parse_error(httpx.Response(resp.status_code, content=raw), self._secrets)
            yield resp

    async def chat_sse_lines(self, body: dict[str, Any], *, timeout: float = 180.0) -> AsyncIterator[dict[str, Any]]:
        """Yield parsed OpenAI SSE data objects from FCC /cove/v1/chat/completions."""
        async with self.chat_stream(body, engine='chat', timeout=timeout) as resp:
            async for line in resp.aiter_lines():
                line = line.strip()
                if not line.startswith('data:'):
                    continue
                payload = line[5:].strip()
                if payload == '[DONE]':
                    break
                try:
                    obj = json.loads(payload)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    yield obj
