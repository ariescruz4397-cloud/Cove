# Cove and Cove Router

Private source snapshot from the deployed Cove staging application, December 26, 2026. Cove integrates Open WebUI and Free Claude Code (FCC) with a unified private coding workspace, real official CLI engines, verified-free routing, quota companion, and activity/checkpoints. Upstream licenses and notices remain in each upstream directory; this snapshot is not a relicensing of their code.

## Repository layout

- **open-webui/** — app backend and Svelte frontend, Cove shell, coding workspace, quota dashboard, branding, tests and lockfiles.
- **fcc/** — actual FCC foundation with Cove-specific APIs and routing, tests and lockfile.
- **quota-companion/** — unpacked source of the shipped browser extension; its deployable ZIP is also under open-webui/static.
- **deployment/** — CLI provisioning and guarded free-cloud relay source. Read its README before deploying; no live configuration or credentials are present.

## Snapshot status

The updated private testing release uses loopback ports 4274 (Cove) and 4275 (FCC), independent of the previous 4174/4175 instance. The release includes a unified Chat/Code experience, official CLI routing with checkpoint and resume, mobile navigation fixes, and Quota Companion 1.1.4 for both port pairs, with quota rows filtered to the active approved free catalog. The free-only testing allowlist admits Gemini 3.5 Flash-Lite, Gemini 4 Hydrogen, Cloudflare GPT-OSS 120B and configured local loopback inference. OpenRouter uses dynamic discovery of explicit zero-price :free text models from the official catalog, with a short fail-closed metadata cache and confirmed free-tier connection. Google and Cloudflare use a separately verified free-tier candidate allowlist (8 Google and 20 Cloudflare at the December 26, 2026 verification). Cloudflare requires a confirmed free-tier account; paid-plan-only models are excluded. Candidate discovery is not normal route approval. The provider Test All action attempts each eligible model once, continues after individual errors (including quota and transport failures), and reports full progress. Newly discovered models must pass an exact live chat test and be explicitly added before entering the composer or combos; the existing four testing routes are retained.

Offline regression and compiled browser workflows passed. Live candidate game tests passed on desktop and mobile for Claude Code, Codex and OpenCode with Gemini 3.5 Flash-Lite, and Codex with Cloudflare GPT-OSS 120B. Antigravity with Gemini 4 Hydrogen passed desktop but failed mobile movement; subsequent repair attempts timed out. Codex uses a private bounded scratch-device compatibility layer; its emulated device behavior is not full POSIX semantics. This is a testing release, not a production certification. The quota companion reads provider dashboards in the browser; Google one-day peak values are not exact remaining balances.

## Development and rebuilding

Use the upstream documentation and package lockfiles. Build the Open WebUI frontend (Node 22, npm ci / npm run build) with the existing Cove private branding configuration (VITE_COVE_PRIVATE_BRANDING=true); Python project dependencies are described in each pyproject.toml and uv.lock. Use separate dedicated non-root service accounts and private data directory. The integrated router and web backend must be configured together. For the original service wiring and local credential paths, consult the pre-existing host through authorized access; never recreate or expose a live credential from this snapshot.

This is a clean source archive, **not** a turnkey environment or database backup. Only source is included. The preceding deployment remains separate. Generated frontend bundles, dependencies, OS provisioned official CLIs, user state, logs, secrets, agent workspaces, old rollback snapshots, and GitHub workflow automation were omitted. A desktop integration key literal was replaced with an environment-supplied value in this export; apparent test keys were replaced with deterministic placeholders. No live provider call was performed for this GitHub source export.

## Upstream foundations
https://github.com/open-webui/open-webui
https://github.com/Alishahryar1/free-claude-code

Keep all required license and attribution notices. Do not enable public access or paid model fallback without explicit authorization.
