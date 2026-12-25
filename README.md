# Cove and Cove Router

Private source snapshot from the deployed Cove staging application, December 25, 2026. Cove integrates Open WebUI and Free Claude Code (FCC) with a unified private coding workspace, real official CLI engines, verified-free routing, quota companion, and activity/checkpoints. Upstream licenses and notices remain in each upstream directory; this snapshot is not a relicensing of their code.

## Repository layout

- **open-webui/** — app backend and Svelte frontend, Cove shell, coding workspace, quota dashboard, branding, tests and lockfiles.
- **fcc/** — actual FCC foundation with Cove-specific APIs and routing, tests and lockfile.
- **quota-companion/** — unpacked source of the shipped browser extension; its deployable ZIP is also under open-webui/static.
- **deployment/** — CLI provisioning and guarded free-cloud relay source. Read its README before deploying; no live configuration or credentials are present.

## Snapshot status

The private test deployment used ports 4174 (Cove) and 4175 (FCC), loopback only. Chat, Claude Code, OpenCode and Antigravity had real marker tests; Codex official CLI was installed and isolated but a live GPT-OSS request stopped at the output token limit before writing files. Do not mark Codex end-to-end verified. The Delete Project and explicit Resume checkpoint route-selection corrections are included.

## Development and rebuilding

Use the upstream documentation and package lockfiles. Build the Open WebUI frontend (Node 22, npm ci / npm run build) with the existing Cove private branding configuration (VITE_COVE_PRIVATE_BRANDING=true); Python project dependencies are described in each pyproject.toml and uv.lock. Use separate dedicated non-root service accounts and private data directory. The integrated router and web backend must be configured together. For the original service wiring and local credential paths, consult the pre-existing host through authorized access; never recreate or expose a live credential from this snapshot.

This is a clean source archive, **not** a turnkey environment or database backup. The original deployment was not modified. Generated frontend bundles, dependencies, OS provisioned official CLIs, user state, logs, secrets, agent workspaces, old rollback snapshots, and GitHub workflow automation were omitted. A desktop integration key literal was replaced with an environment-supplied value in this export; apparent test keys were replaced with deterministic placeholders. No test against live paid/free providers was performed as part of this export.

## Upstream foundations
https://github.com/open-webui/open-webui
https://github.com/Alishahryar1/free-claude-code

Keep all required license and attribution notices. Do not enable public access or paid model fallback without explicit authorization.
