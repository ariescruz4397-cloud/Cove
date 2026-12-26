"""CoveModelRouter: strict free-only route resolution for FCC's native handlers."""

from free_claude_code.application.routing import (
    ModelRouter,
    ProviderModelCandidate,
    ProviderModelTarget,
    ResolvedModelRoute,
)
from free_claude_code.application.errors import InvalidRequestError
from free_claude_code.config.settings import Settings
from free_claude_code.core.trace import trace_event

COMBO_PREFIX = "cove:combo:"
MODEL_PREFIX = "cove:model:"
SUBSCRIPTION_PREFIX = "cove:subscription:"


def route_kind(model: str) -> tuple[str, str]:
    if model.startswith(SUBSCRIPTION_PREFIX):
        return "subscription", model[len(SUBSCRIPTION_PREFIX):]
    if model.startswith(COMBO_PREFIX):
        return "combo", model[len(COMBO_PREFIX):]
    if model.startswith(MODEL_PREFIX):
        return "model", model[len(MODEL_PREFIX):]
    return "model", model


class CoveModelRouter(ModelRouter):
    """Resolve only verified free models or explicit free-only combos.

    Pinned models never receive fallbacks. Combos receive only verified free
    candidates in priority or round-robin order. Bare Claude/alias names that could
    map to a paid settings.model are rejected outright.
    """

    def __init__(self, settings: Settings, service) -> None:
        super().__init__(settings)
        self._service = service

    def _target_for_ref(self, ref: str) -> ProviderModelTarget:
        provider_id, sep, model_id = ref.partition("/")
        if not sep or not provider_id or not model_id:
            raise InvalidRequestError(f"Invalid provider/model reference: {ref}")
        if provider_id not in self._settings.provider_ids:
            raise InvalidRequestError(f"Unknown provider in reference: {ref}")
        return self._target(provider_id, model_id)

    def _ordered_combo_targets(self, combo_id: str, combo: dict, engine: str | None = None) -> tuple[ProviderModelTarget, ...]:
        raw_targets = list(combo.get("targets") or [])
        refs = [
            str(t.get("model") if isinstance(t, dict) else t)
            for t in raw_targets
        ]
        fallback_enabled = bool(combo.get("fallback", True))
        strategy = combo.get("strategy", "priority")

        ready: list[ProviderModelTarget] = []
        skipped: list[str] = []
        for ref in dict.fromkeys(refs):
            if not ref or ref == "None":
                continue
            el = self._service.eligibility_for(ref, self._settings)
            if el.supported_provider and el.state == "disconnected":
                skipped.append(ref)
                continue
            if not el.supported_provider or not el.free:
                # Fail closed: a combo must never silently drop a non-free entry or route to it.
                raise InvalidRequestError(
                    f"Combo '{combo_id}' includes non-free or unsupported target '{ref}'; refusing to route."
                )
            if engine:
                from free_claude_code.cove.policy import check_engine_model
                if not check_engine_model(engine, el)[0]:
                    skipped.append(ref)
                    continue
            if not el.ready or self._service.is_cooled_down(ref):
                skipped.append(ref)
                continue
            ready.append(self._target_for_ref(ref))

        if not ready:
            raise InvalidRequestError(
                f"Combo '{combo_id}' has no currently ready free targets (skipped: {', '.join(skipped) or 'none configured'})."
            )

        if strategy == "round_robin":
            offset = self._service.store.next_rotation(combo_id, len(ready))
            ordered = ready[offset:] + ready[:offset]
        else:
            ordered = ready

        ordered_targets = ordered if fallback_enabled else ordered[:1]
        trace_event(
            stage="routing",
            event="cove.combo.resolved",
            source="application",
            combo_id=combo_id,
            strategy=strategy,
            primary=ordered_targets[0].provider_model_ref,
            fallbacks=[t.provider_model_ref for t in ordered_targets[1:]],
            skipped_unready=skipped,
        )
        return tuple(ordered_targets)

    def resolve(self, claude_model_name: str, *, engine: str | None = None) -> ResolvedModelRoute:
        kind, ident = route_kind(claude_model_name.strip())
        if kind == "subscription":
            if not self._service.subscription_model_allowed(ident):
                raise InvalidRequestError("Connect ChatGPT through FCC and explicitly select an available subscription model.")
            return ResolvedModelRoute(original_model=claude_model_name,primary=self._target_for_ref(ident),
                fallbacks=(),reasoning_preference=self._settings.reasoning_policy)
        if kind == "combo":
            combo = self._service.store.get_combo(ident)
            if combo is None or not combo.get("enabled", True):
                raise InvalidRequestError(f"Cove free combo '{ident}' does not exist or is disabled.")
            ordered = self._ordered_combo_targets(ident, combo, engine)
            primary = ordered[0]
            fallbacks = tuple(
                ProviderModelCandidate(target=t) for t in ordered[1:]
            )
            return ResolvedModelRoute(
                original_model=claude_model_name,
                primary=primary,
                fallbacks=fallbacks,
                reasoning_preference=self._settings.reasoning_policy,
            )

        ref = ident
        provider_id = ref.partition("/")[0]
        if not provider_id or "/" not in ref:
            raise InvalidRequestError(
                f"Model '{claude_model_name}' is not an explicit Cove free route. Select a verified free provider/model or cove:combo:<id>."
            )
        el = self._service.eligibility_for(ref, self._settings)
        if not el.supported_provider:
            raise InvalidRequestError(f"Unsupported provider for Cove route: {el.reason}")
        if not el.free:
            raise InvalidRequestError(f"Model '{ref}' is not verified free: {el.reason}")
        if not el.configured:
            raise InvalidRequestError(f"Provider is not configured for '{ref}': {el.reason}")
        if not el.capabilities.get("chat"):
            raise InvalidRequestError(f"Model '{ref}' is not a chat model.")
        if not el.ready:
            raise InvalidRequestError(f"Model '{ref}' requires approval: {el.reason}")

        if self._service.is_cooled_down(ref):
            raise InvalidRequestError("Pinned free model is cooling down. Retry later or select another route.")
        primary = self._target_for_ref(ref)
        return ResolvedModelRoute(
            original_model=claude_model_name,
            primary=primary,
            # Pinned model: never silently swap to another model.
            fallbacks=(),
            reasoning_preference=self._settings.reasoning_policy,
        )
