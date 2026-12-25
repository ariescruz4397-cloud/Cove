"""Cove platform extensions layered on top of Free Claude Code.

This package never replaces FCC's gateway core. It reuses ModelRouter, the native
Chat/Messages/Responses handlers, ProviderExecutor and stream_model_candidates
with a verified free-only route policy.
"""

COVE_EXTENSION_VERSION = "0.1.0"
