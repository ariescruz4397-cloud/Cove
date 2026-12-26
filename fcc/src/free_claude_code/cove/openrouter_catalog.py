"""Read-only, fail-closed OpenRouter free model discovery.

Only explicit :free variants with zero prices and text input/output are admitted.
This endpoint is public; no provider credentials or inference requests are used.
"""
from decimal import Decimal, InvalidOperation
import json
import re
import threading
import time
from typing import Callable
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

CATALOG_URL = "https://openrouter.ai/api/v1/models"
OFFICIAL_BASE_URL = "https://openrouter.ai/api/v1"
FREE_ID = re.compile(r"^[~a-zA-Z0-9][a-zA-Z0-9_.~-]{0,99}/[a-zA-Z0-9][a-zA-Z0-9_.~-]{0,149}:free$")
MAX_BYTES = 8 * 1024 * 1024


def _zero(value: object) -> bool:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return False
    try:
        number = Decimal(str(value))
        return number.is_finite() and number == 0
    except (InvalidOperation, ValueError):
        return False


def parse_free_models(payload: object) -> dict[str, bool]:
    """Return exact current free text-model IDs and advertised tool support."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("OpenRouter catalog is not a model list")
    result: dict[str, bool] = {}
    seen: set[str] = set()
    for row in payload["data"]:
        if not isinstance(row, dict):
            continue
        model = row.get("id")
        if not isinstance(model, str) or not FREE_ID.fullmatch(model):
            continue
        # Duplicate or conflicting metadata must not silently certify a model.
        if model in seen:
            result.pop(model, None)
            continue
        seen.add(model)
        pricing = row.get("pricing")
        if not isinstance(pricing, dict) or not {"prompt", "completion"} <= pricing.keys():
            continue
        if not all(_zero(price) for price in pricing.values()):
            continue
        architecture = row.get("architecture")
        if not isinstance(architecture, dict):
            continue
        inputs, outputs = architecture.get("input_modalities"), architecture.get("output_modalities")
        if not isinstance(inputs, list) or not isinstance(outputs, list) or "text" not in inputs or "text" not in outputs:
            continue
        parameters = row.get("supported_parameters")
        result[model] = isinstance(parameters, list) and "tools" in parameters
    return result


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_catalog() -> object:
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    req = Request(CATALOG_URL, headers={"Accept": "application/json", "User-Agent": "Cove-free-catalog/1"})
    with opener.open(req, timeout=5) as response:
        if response.status != 200 or response.geturl() != CATALOG_URL:
            raise ValueError("OpenRouter catalog is not authoritative")
        body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise ValueError("OpenRouter catalog exceeded size limit")
    return json.loads(body)


class OpenRouterFreeCatalog:
    """Short in-memory cache. Failed refreshes clear admission, never reuse stale pricing."""

    def __init__(self, fetch: Callable[[], object] = _fetch_catalog, clock: Callable[[], float] = time.monotonic):
        self._fetch = fetch
        self._clock = clock
        self._models: dict[str, bool] = {}
        self._next_refresh = float("-inf")
        self._lock = threading.Lock()

    def models(self) -> dict[str, bool]:
        with self._lock:
            if self._clock() >= self._next_refresh:
                try:
                    self._models = parse_free_models(self._fetch())
                    self._next_refresh = self._clock() + 60
                except Exception:
                    self._models = {}
                    self._next_refresh = self._clock() + 15
            return dict(self._models)


_live_catalog = OpenRouterFreeCatalog()


def verified_openrouter_models() -> dict[str, bool]:
    return _live_catalog.models()
