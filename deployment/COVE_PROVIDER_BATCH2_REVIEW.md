# Batch 2 review and release changelog · 27 December 2026 Manila

**Decision.** This candidate is ready for review as a guarded directory and validation update. It enables **zero** new inference routes. Do not release the earlier owner-attestation-only candidate by itself.

## Changelog

- Previous cycle (reported by Serene) shipped 875365f, kept the subscription relay disabled and retained existing data. The 05:19 Manila outage was a missing local tunnel. Serene restored loopback-only forwarding at 05:22. This review makes no tunnel or service changes.
- Verified main `875365f216bc3245bc4be38a5048f0897caeb0e8` and direct child `b4f9c882064c5966891ada74d2fb38a541c6e702`, tree `999f51166a134dd2ca4048e82412639d3b6dd12f`. This review supersedes the activation assumptions in COVE_PROVIDER_BATCH2_QA.md.
- The original candidate bound owner confirmation to a credential. That detects rotation but a paid key can have a matching binding. Four new options therefore show the verification blocker and documentation, without secret fields or a submit action. The selector has 10 existing choices, 4 awaiting verification, 7 separate research entries and 1 manual account flow. Managed accounts retain their 3-provider guard.
- FCC refuses connection, reconnect and routing for the four unverified plans, including existing approval and internal test contexts. A failed eligibility check does not trigger model discovery for CLōD. Unscoped rate headers are not converted to daily or minute balances. The native order contract includes CLōD, ModelScope and the prior Routeway entry. Existing non-Cove adapters for NIM and Cohere were not disabled.
- CLōD and ModelScope, the two new native profiles, also refuse inference just before opening the stream, after conversion and header merging. CLōD validation now measures the normalized UTF-8 body with forced streaming and output fields, rejects non-function histories and mixed media, and checks model syntax. The cap is a size check, never evidence of cost. The catalog parser rejects malformed metadata and duplicate entries. Do not remove the route or transport stops without independent account verification and new tests.

## Evidence and remaining requirements

- [CLōD keys](https://app.clod.io/docs/keys-and-usage) and [free usage](https://app.clod.io/docs/free-usage) describe sandbox budgets and paid overflow. The key-management interface requires privileged access. The pages differ in their wording about sandbox allowances. An ordinary key did not yield a documented no-spend proof. No management credentials were requested.
- [Cohere check-api-key](https://docs.cohere.com/reference/check-api-key) documents validity and optional owner and organization IDs. It does not attest trial status. [Cohere limits](https://docs.cohere.com/docs/rate-limits) distinguish trial, evaluation and paid keys.
- [NVIDIA](https://docs.api.nvidia.com/nim/docs/product) documents free developer access for prototyping and testing. A listed endpoint does not establish the account entitlement or a hard spending boundary.
- The [ModelScope public page](https://modelscope.cn/docs/model-service/API-Inference/intro) did not expose sufficient text to establish first-party-only routing or billing status. The linked post returned a Notebook title. Exact candidate IDs remain unverified. No additional model was approved.
- A future integration needs authoritative evidence for the exact credential, endpoint, account and usage restrictions before admission. Recheck after rotation or expiry, retain no-paid-fallback rules and require the exact live model test and manual Add. No keys, provider accounts, authenticated requests, inference, actual key rotations, billing or live services were used for verification. Public documentation only. No live free-tier success is claimed.

## Offline validation

From a clean checkout, use FCC's locked dependencies with synthetic configuration in a no-network sandbox. Python 3.14 was used here. Six pytest-related wheels were checked against fcc/uv.lock and unpacked only into QA scratch. Set PYTHONPATH to FCC src, FCC root and FCC tests. No per-model timeout change.

- 304 passed in FCC. From fcc run `python -m pytest -o addopts= -q -p no:cacheprovider --tb=short tests/config/test_provider_catalog.py tests/config/test_provider_settings.py tests/contracts/test_provider_catalog_order.py tests/contracts/test_admin_provider_manifest.py tests/contracts/test_provider_smoke_routing.py tests/providers/test_openai_chat_media_support.py tests/providers/test_openai_chat_output_cap.py tests/providers/test_openai_chat_reasoning.py tests/providers/test_openai_chat_stream_output.py tests/providers/test_openai_chat_tool_names.py tests/providers/test_openai_chat_transport.py tests/providers/test_openai_chat_usage.py tests/providers/test_cove_batch_transport.py tests/application/test_model_fallback_decision.py tests/application/test_model_fallback_decisions.py tests/application/test_routing.py tests/providers/test_open_router.py`.
- 27 passed with `python -B -m unittest test_provider_release test_cove_model_approval test_cove_openrouter_catalog`. Covers real ASGI routes with synthetic auth, hard refusal with attested keys, retained profiles, internal probes, native loader contracts, account removal, unknown quota, cache expiry and rejection, cutoff boundaries, free combos, exact approval and Test All. A separate simulated future eligibility test exercises binding replacement and multiple-key rejection without granting real access.
- 21 passed with `python -B open-webui/backend/tests/cove/test_cove_review_stdlib.py`. `node quota-companion/catalog-test.cjs` passed.
- Eight Edge runs passed with `node deployment/provider-ui.cjs` at 375 and 1300 px in light and dark, each in direct and managed modes. Set COVE_STATIC to the extracted build and PLAYWRIGHT_PATH to playwright-core. Browser HTTP and WebSocket requests were intercepted. No live login or mobile hardware was used. Screenshots are outside Git.
- Built in 4m56s using the private staging Vite configuration, read-only locked dependencies and isolated non-root build with CPU and memory limits. Upstream build warnings remain. The code-only graph omitted a SQL fixture. Source and runtime tests were used for confirmation.

## Release and rollback

Private QA directory on MacNAS is `/var/lib/antigravity-dev/home/projects/Cove-qa-batch-b4f9c88-20261227/`. Its 11 runtime source entries matched Windows. SHA-256 digests follow.

| Artifact | SHA-256 |
| --- | --- |
| sources.sha256 | `5a8ac4689fc337bd3bc6260b8033fbd9788fb5fd6879e0720bfe5ea9f27f40e8` |
| frontend.tar.gz | `df7b6bc87d628dee6942f6c64015f8bc52b90314826827e74c75537d32d919f4` |
| frontend.sha256, 5,170 files | `3f34b33d8c53cfa2f371ca76ba43cc1c27f149b383742901cd280d76af261fe3` |
| build/index.html | `330e9a0712aa7f8b25dee0ff7ebed5a9d4282b414e8a45576e7eb1d77d2fb955` |
| _app/immutable/entry/app.BWlNHVWN.js | `2f5b12188b18c763330448144f4e21d4a9657732bd23b5c8eaf67bab5855c0bd` |
| _app/immutable/nodes/40.B4bBXP8e.js | `e80fbdb931167916b3c392dfc005e5a519ab4fa9171230311404e67533f006dd` |

The browser loaded the listed entry and selector in every run. The start chunk alone is insufficient to distinguish revisions. The Companion ZIP is unchanged.

Serene should recheck live drift, idle state and manifests before any separately approved release. Back up the immutable release and service targets. Stage the full reviewed FCC source and matching frontend together, preserve prior chunks, account settings, data and approved profiles. Check 4274/4275 health, served asset hashes, blocked cards, existing combos and Companion. No automated live probes. If a regression appears, restore the previous 875365f release targets and restart only affected idle services. Never overwrite user data or change 4174/4175.
