"""Pinned cc-clone and official Codex/OpenCode/Antigravity sandbox runner.

Security boundaries:
- Runs ONLY inside ``LinuxBwrap`` OS sandbox via ``cli_sandbox`` (user/mount/pid/net/uts
  namespaces, read-only /usr and /opt/cove-cli, workspace staged copy only, CapEff=0,
  NoNewPrivs=1, rlimits, --unshare-net with zero external network interfaces).
- Untrusted model code gets NO real credentials and NO user/host dotfiles: host broker
  injects the real FCC gateway token outside the sandbox; per-job ephemeral bridge token
  lives only in the init process relay memory.
- Free-only eligibility is verified server-side before launch and for EVERY handoff
  candidate. Quota/rate-limit handoffs switch only to explicitly verified free routes
  (never another engine, never a paid model) and carry workspace checkpoint continuity.
- No silent fallback to custom loops or host execution: if CLI binary, OS sandbox or
  route eligibility is unprovisioned, engine options are reported unavailable with a
  specific reason and job submission fails closed with a typed error.
"""

from __future__ import annotations

import asyncio
import tempfile
import hashlib
import inspect
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import time
from typing import Any, Awaitable, Callable

try:
    from .cli_spec import (
        PINNED_VERSIONS,
        CLAUDE_CODE_NPM_PACKAGE,
        CLAUDE_CODE_NPM_SRI,
        CLAUDE_CODE_LINUX_X64_PACKAGE,
        CLAUDE_CODE_LINUX_X64_SRI,
        CODEX_NPM_PACKAGE,
        CODEX_NPM_SRI,
        CODEX_PLATFORM_SRI,
        build_claude_argv,
        build_codex_argv,
        build_claude_env,
        build_codex_env,
        check_flag_contract,
        parse_claude_line,
        parse_codex_line,
        classify_failure_text,
        normalize_cli_events,
        build_opencode_config, build_opencode_argv, build_antigravity_argv,
        parse_opencode_line, parse_antigravity_line,
    )
    from .cli_sandbox import (
        probe_bwrap_sandbox,
        stage_workspace_files,
        collect_workspace_files,
        build_bwrap_argv,
        SANDBOX_INIT_SOURCE,
    )
    from .gateway_broker import ScopedGatewayBroker
    from .host_diagnostics import collect, prepare_bindings, PROMPT_INSTRUCTIONS
except ImportError:
    from cli_spec import (  # type: ignore
        PINNED_VERSIONS,
        CLAUDE_CODE_NPM_PACKAGE,
        CLAUDE_CODE_NPM_SRI,
        CLAUDE_CODE_LINUX_X64_PACKAGE,
        CLAUDE_CODE_LINUX_X64_SRI,
        CODEX_NPM_PACKAGE,
        CODEX_NPM_SRI,
        CODEX_PLATFORM_SRI,
        build_claude_argv,
        build_codex_argv,
        build_claude_env,
        build_codex_env,
        check_flag_contract,
        parse_claude_line,
        parse_codex_line,
        classify_failure_text,
        normalize_cli_events,
        build_opencode_config, build_opencode_argv, build_antigravity_argv,
        parse_opencode_line, parse_antigravity_line,
    )
    from cli_sandbox import (  # type: ignore
        probe_bwrap_sandbox,
        stage_workspace_files,
        collect_workspace_files,
        build_bwrap_argv,
        SANDBOX_INIT_SOURCE,
    )
    from gateway_broker import ScopedGatewayBroker  # type: ignore
    from host_diagnostics import collect, prepare_bindings, PROMPT_INSTRUCTIONS  # type: ignore

CC_SHA256 = "2d6dcd1194c98d96f144cb338d6aea9490de4e9dd4f5169ec825394ed9575f7f"
CC_NODE = ["/usr/bin/node", "--disable-wasm-trap-handler", "--max-old-space-size=128"]

PACKAGE_EXPECTATIONS = {
    "codex": {
        "package": CODEX_NPM_PACKAGE,
        "version": PINNED_VERSIONS["codex"],
        "sri": CODEX_NPM_SRI,
        "platformPackage": "@openai/codex-linux-x64 (npm:@openai/codex@0.180.0-linux-x64)",
        "platformSri": CODEX_PLATFORM_SRI,
    },
}

RELEASE_EXPECTATIONS = {
    "opencode": {"package": "opencode-linux-x64-baseline", "version": PINNED_VERSIONS["opencode"],
        "archiveDigest": "sha256:563b5d663637226b6e3bb4bb6803281bc39b0d2cd88db06d674b6420aab009b0",
        "binarySha256": "e6543f6e5c39c40971ba38afd1819ac852c29ac735b5a89065d3d148d47f27ad"},
    "antigravity": {"package": "antigravity-cli-linux-x64", "version": PINNED_VERSIONS["antigravity"],
        "archiveDigest": "sha512:ec5844c3130cd78b9ccdb10ec9bf6f6ec960933b4cc3efe7c23c6a80b4635591d2a4b3cc9d8e25c5afe0b60adddca3452cbea67112bade42f09240ad5e1d3272",
        "binarySha256": "043f28fec0cb2dcf11e48e3789bef1c3588ed820a852bb0f02ddcd666132c9b9"},
}

RELAY_PORT_TOKEN = "__COVE_RELAY_PORT__"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_relative_to(child: str, parent: str) -> bool:
    norm_c = os.path.normcase(os.path.normpath(child))
    norm_p = os.path.normcase(os.path.normpath(parent)).rstrip('/\\')
    return norm_c == norm_p or norm_c.startswith(norm_p + os.sep)


class OfficialCliEngineRunner:
    """Runs verified coding engines inside Linux bwrap OS sandboxes only."""

    def __init__(
        self,
        *,
        provision_root: str | Path,
        bwrap_probe_fn: Callable[..., dict[str, Any]] | None = None,
        allow_test_double: bool = False,
        test_cli_overrides: dict[str, dict[str, Any]] | None = None,
        preflight_timeout: float = 25.0,
    ) -> None:
        self.provision_root = Path(provision_root)
        self._bwrap_probe = bwrap_probe_fn or probe_bwrap_sandbox
        self.allow_test_double = bool(allow_test_double)
        self.test_cli_overrides = test_cli_overrides or {}
        self.preflight_timeout = float(preflight_timeout)
        self._hash_cache: dict[str, tuple[int, int, str]] = {}
        self._preflight_cache: dict[str, dict[str, Any]] = {}

    # ---------------- Provisioning & pre-flight gates ----------------

    def _cached_sha256(self, path: Path) -> str:
        st = path.stat()
        key = str(path.resolve())
        cached = self._hash_cache.get(key)
        if cached and cached[0] == st.st_size and cached[1] == st.st_mtime_ns:
            return cached[2]
        digest = _sha256_file(path)
        self._hash_cache[key] = (st.st_size, st.st_mtime_ns, digest)
        return digest

    def _resolve_manifest(self, engine: str) -> tuple[dict[str, Any] | None, str | None, str | None]:
        """Return (normalized_spec, missing_code, reason)."""
        if self.allow_test_double and engine in self.test_cli_overrides:
            ov = dict(self.test_cli_overrides[engine])
            cli_dir = ov.get("cliDir")
            bin_in_sb = ov.get("binaryInSandbox") or ""
            if not cli_dir or not bin_in_sb.startswith("/opt/cove-cli/"):
                return None, "CLI_TEST_DOUBLE_INCOMPLETE", "Test double override requires cliDir and binaryInSandbox under /opt/cove-cli/."
            rel = ov.get("binaryRelpath") or bin_in_sb[len("/opt/cove-cli/"):]
            bin_host = Path(cli_dir).joinpath(*rel.split("/")).resolve()
            if not _is_relative_to(str(bin_host), str(Path(cli_dir).resolve())) or not bin_host.is_file():
                return None, "CLI_TEST_DOUBLE_INCOMPLETE", "Test double binary file missing or outside cliDir."
            ov["binaryRelpath"] = rel
            ov["is_test_double"] = True
            return ov, None, None

        if engine == "claude":
            # A different immutable directory. Never consult a legacy Claude installation.
            root = self.provision_root / "cc-clone"
            entry = root / "runtime.cjs"
            try:
                valid = (not root.is_symlink() and not entry.is_symlink() and entry.is_file()
                         and entry.stat().st_nlink == 1 and list(root.iterdir()) == [entry]
                         and _sha256_file(entry) == CC_SHA256)
            except OSError:
                valid = False
            if not valid:
                return None, "CC_CLONE_UNVERIFIED", (
                    f"Missing or unverified cc-clone {PINNED_VERSIONS[engine]}. "
                    "Provision only the pinned runtime.cjs in cc-clone/. No engine substitution.")
            return {"cliDir": str(root.resolve()), "binaryInSandbox": "/opt/cove-cli/runtime.cjs",
                    "binaryRelpath": "runtime.cjs", "binarySha256": CC_SHA256,
                    "ccClone": True, "is_test_double": False}, None, None

        manifest_path = self.provision_root / engine / "provisioning.json"
        if not manifest_path.is_file():
            if engine in RELEASE_EXPECTATIONS:
                return None, "CLI_BINARY_NOT_PROVISIONED", f"Official pinned {engine} release is not provisioned in Cove."
            exp = PACKAGE_EXPECTATIONS[engine]
            return None, "CLI_BINARY_NOT_PROVISIONED", (
                "Official Codex CLI is not provisioned inside the lab. "
                f"Dot must install pinned {exp['package']}@{exp['version']} (plus Linux platform package {exp['platformPackage']}) "
                f"into {self.provision_root / engine} and write a verified provisioning.json (see CLI_ENGINE_INTEGRATION_PLAN.md)."
            )
        try:
            m = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return None, "CLI_PROVISIONING_MANIFEST_INVALID", f"provisioning.json is unreadable ({type(exc).__name__})."

        if engine in RELEASE_EXPECTATIONS:
            exp = RELEASE_EXPECTATIONS[engine]
            if m.get("provider") != "official-release" or any(str(m.get(k)) != str(v) for k,v in exp.items()):
                return None, "CLI_INTEGRITY_MISMATCH", "Pinned official release manifest or binary digest mismatch."
        else:
            exp = PACKAGE_EXPECTATIONS[engine]
            if m.get("provider") != "official-npm":
                return None, "CLI_PROVISIONING_SOURCE_UNVERIFIED", (
                    "provisioning.json provider is not 'official-npm'. Refusing non-official or unverified CLI builds."
                )
            if str(m.get("package")) != exp["package"] or str(m.get("version")) != exp["version"]:
                return None, "CLI_VERSION_MISMATCH", (
                    f"Provisioned CLI package/version '{m.get('package')}@{m.get('version')}' does not match pinned official "
                    f"{exp['package']}@{exp['version']}. Update provisioning explicitly to change version."
                )
            if str(m.get("sri")) != exp["sri"] or str(m.get("platformSri")) != exp["platformSri"]:
                return None, "CLI_INTEGRITY_MISMATCH", (
                    "Provisioned npm SRI integrity hashes do not match the pinned official release SRI hashes."
                )

        cli_dir = str(m.get("cliDir") or "")
        binary_rel = str(m.get("binaryRelpath") or "")
        binary_in_sandbox = str(m.get("binaryInSandbox") or "")
        if not cli_dir or not os.path.isdir(cli_dir):
            return None, "CLI_INSTALL_DIR_MISSING", f"Provisioned CLI directory does not exist: {cli_dir or '(unset)'}"
        if not binary_rel or os.path.isabs(binary_rel) or ".." in Path(binary_rel).parts:
            return None, "CLI_BINARY_PATH_INVALID", "binaryRelpath in provisioning.json must be a safe relative path."
        resolved_host = Path(cli_dir).joinpath(*binary_rel.split("/")).resolve()
        if not _is_relative_to(str(resolved_host), str(Path(cli_dir).resolve())) or not resolved_host.is_file():
            return None, "CLI_BINARY_FILE_MISSING", f"Coding runtime binary file not found safely inside cliDir: {binary_rel}"
        # Symlinks are allowed inside cliDir (npm bin links), but target must stay inside cliDir.
        resolved_cli_root = Path(cli_dir).resolve()
        real_rel = os.path.relpath(str(resolved_host), str(resolved_cli_root)).replace(os.sep, "/")

        expected_sb_path = binary_in_sandbox or f"/opt/cove-cli/{real_rel}"
        if not expected_sb_path.startswith("/opt/cove-cli/") or ".." in expected_sb_path.split("/"):
            return None, "CLI_SANDBOX_PATH_INVALID", "binaryInSandbox must resolve strictly under /opt/cove-cli/."
        expected_sb_path = str(PurePosixPath(expected_sb_path))
        # Cross-check mapping matches resolved host binary inside cliDir.
        mapped_host = Path(cli_dir).joinpath(*expected_sb_path[len("/opt/cove-cli/"):].split("/")).resolve()
        if mapped_host != resolved_host:
            # If manifest binaryInSandbox pointed at symlink, align to resolved file inside cliDir.
            expected_sb_path = f"/opt/cove-cli/{real_rel}"

        sha_expected = str(m.get("binarySha256") or "").strip().lower()
        if len(sha_expected) != 64 or any(c not in "0123456789abcdef" for c in sha_expected):
            return None, "CLI_BINARY_HASH_NOT_RECORDED", "provisioning.json is missing a valid 64-hex binarySha256."

        return {
            "cliDir": str(resolved_cli_root),
            "binaryInSandbox": expected_sb_path,
            "binaryRelpath": real_rel,
            "binarySha256": sha_expected,
            "is_test_double": False,
        }, None, None

    def _verify_binary_digest(self, spec: dict[str, Any]) -> tuple[bool, str | None]:
        resolved = Path(spec["cliDir"]).joinpath(*spec["binaryRelpath"].split("/")).resolve()
        digest = self._cached_sha256(resolved)
        if digest != str(spec["binarySha256"]).lower():
            return False, "CLI_BINARY_SHA256_MISMATCH"
        return True, digest

    def _run_bwrap_preflight(self, cli_dir: str, binary_in_sandbox: str, engine: str, manifest_spec: dict[str, Any]) -> dict[str, Any]:
        """Run --version and --help inside an isolated network-disabled bwrap sandbox (cached by sha)."""
        if manifest_spec.get("ccClone"):
            run_target = [*CC_NODE, binary_in_sandbox]
        elif binary_in_sandbox.endswith(".js"):
            run_target = ["/usr/bin/node", binary_in_sandbox]
        elif binary_in_sandbox.endswith(".py"):
            run_target = ["/usr/bin/python3", binary_in_sandbox]
        else:
            run_target = [binary_in_sandbox]

        def run_inner(inner_argv: list[str]) -> tuple[int, str, str]:
            argv = [
                "bwrap",
                "--unshare-user", "--unshare-net", "--unshare-ipc", "--unshare-pid", "--unshare-uts",
                "--die-with-parent", "--new-session",
                "--ro-bind", "/usr", "/usr",
                "--symlink", "usr/bin", "/bin",
                "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64",
                "--tmpfs", "/tmp", "--tmpfs", "/etc",
                *(["--proc", "/proc", "--dev", "/dev"] if engine == "opencode" else []),
                "--ro-bind", str(cli_dir), "/opt/cove-cli",
                "--dir", "/tmp/empty-home", "--chdir", "/tmp/empty-home",
                "--clearenv", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/tmp/empty-home",
                "--setenv", "CLAUDE_CONFIG_DIR", "/tmp/empty-home/.claude",
                "--setenv", "CODEX_HOME", "/tmp/empty-home/.codex",
                "--setenv", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1",
                "--setenv", "DISABLE_TELEMETRY", "1",
                "/usr/bin/python3", "-c",
                (
                    "import subprocess,sys\n"
                    "p=subprocess.run(sys.argv[1:],capture_output=True,text=True,timeout=18)\n"
                    "sys.stdout.write(p.stdout)\n"
                    "sys.stderr.write(p.stderr)\n"
                    "sys.exit(p.returncode)\n"
                ),
                *inner_argv,
            ]
            r = subprocess.run(argv, capture_output=True, text=True, timeout=self.preflight_timeout)
            return r.returncode, r.stdout or "", r.stderr or ""

        v_rc, v_out, v_err = run_inner([*run_target, "--version"])
        if v_rc != 0:
            return {"ok": False, "reason": f"CLI --version failed inside sandbox (rc={v_rc}): {(v_err or v_out)[:600]}"}
        version_out = v_out.strip()
        # For codex check `exec --help`; for claude top-level --help.
        help_suffix = manifest_spec.get("helpArgs") or (["exec", "--help"] if engine == "codex" else ["run", "--help"] if engine == "opencode" else ["--help"])
        h_args = [*run_target, *help_suffix]
        h_rc, h_out, h_err = run_inner(h_args)
        return {"ok": h_rc == 0, "version_out": version_out, "help_text": h_out or h_err, "help_rc": h_rc}

    def provisioning_status(self, engine: str, *, verify_runtime: bool = True) -> dict[str, Any]:
        base: dict[str, Any] = {
            "engine": engine,
            "available": False,
            "code": "ENGINE_UNSUPPORTED",
            "reason": f"Unknown engine '{engine}'.",
            "missing": [],
            "pinnedVersion": PINNED_VERSIONS.get(engine),
            "executionMode": "synthetic-test-double" if self.allow_test_double else ("cc-clone" if engine == "claude" else "official-cli"),
            "fixture": bool(self.allow_test_double),
            "sandboxSummary": "Linux bwrap user/mount/pid/net namespaces; --unshare-net (no external network); per-job AF_UNIX free-only gateway broker; CapEff=0; NoNewPrivs=1; staged workspace only.",
        }
        if engine not in PINNED_VERSIONS:
            return base

        sandbox = self._bwrap_probe()
        base["checks"] = {"osSandbox": sandbox}
        missing: list[str] = []
        reasons: list[str] = []
        if not sandbox.get("available"):
            missing.append("linux_os_sandbox_bwrap")
            reasons.append(str(sandbox.get("reason") or "Linux bwrap OS sandbox is not available."))

        m_spec, m_code, m_reason = self._resolve_manifest(engine)
        if m_spec is None:
            missing.append("pinned_cc_clone" if engine == "claude" else "official_pinned_cli_" + engine)
            all_reasons = [*reasons, m_reason or "CLI binary is not provisioned."]
            base["code"] = "CLI_VERSION_MISMATCH" if (m_code == "CLI_VERSION_MISMATCH" and not reasons) else "CLI_ENGINE_UNPROVISIONED"
            base["missing"] = missing
            base["reason"] = " ".join(all_reasons)
            base["checks"]["cliBinary"] = {"provisioned": False, "reason": m_reason, "code": m_code}
            return base

        ok_hash, digest_or_reason = self._verify_binary_digest(m_spec)
        base["checks"]["cliBinary"] = {
            "provisioned": True,
            "sha256Ok": ok_hash,
            "testDouble": bool(m_spec.get("is_test_double")),
        }
        if not ok_hash:
            missing.append("verified_cli_binary_sha256")
            base["code"] = digest_or_reason or "CLI_BINARY_SHA256_MISMATCH"
            base["missing"] = missing
            base["reason"] = "Coding runtime binary SHA-256 does not match its provisioning manifest. Refusing to run tampered/unverified binary."
            return base

        if verify_runtime and self._bwrap_probe().get("available"):
            digest = str(digest_or_reason)
            pre = self._preflight_cache.get(digest)
            if pre is None:
                raw = self._run_bwrap_preflight(m_spec["cliDir"], m_spec["binaryInSandbox"], engine, m_spec)
                self._help_text_cache = getattr(self, "_help_text_cache", {})
                if raw.get("help_text"):
                    self._help_text_cache[m_spec["cliDir"] + "|" + m_spec["binaryInSandbox"]] = raw["help_text"]
                if not raw.get("ok"):
                    pre = {"ok": False, "reason": raw.get("reason") or "CLI help invocation failed inside sandbox."}
                else:
                    pre = None
                    if not m_spec.get("is_test_double"):
                        expected_ver = PINNED_VERSIONS[engine]
                        if expected_ver not in raw["version_out"]:
                            pre = {"ok": False, "reason": f"CLI --version reported '{raw['version_out'][:80]}' instead of pinned {expected_ver}."}
                    if pre is None:
                        if m_spec.get("ccClone"):
                            ok_contract = raw["help_text"].strip() == "cc-clone --run MODEL TURNS PROMPT"
                            missing_toks = ["--run"]
                        else:
                            ok_contract, missing_toks = check_flag_contract(engine, raw["help_text"])
                        if not ok_contract:
                            pre = {"ok": False, "reason": f"CLI help output missing required flags: {', '.join(missing_toks)}", "missingTokens": missing_toks}
                        else:
                            pre = {"ok": True, "versionOut": raw["version_out"], "helpText": raw["help_text"]}
                self._preflight_cache[digest] = pre
            base["checks"]["flagContract"] = {k: v for k, v in pre.items() if k != "helpText"}
            if not pre.get("ok"):
                missing.append("cli_flag_or_version_contract")
                reasons.append(str(pre.get("reason") or "CLI flag/version contract check failed."))
                base["code"] = "CLI_FLAG_OR_VERSION_CONTRACT_FAILED"

        if missing:
            base["code"] = "CLI_ENGINE_UNPROVISIONED"
            base["missing"] = missing
            base["reason"] = " ".join(reasons) if reasons else "Engine runtime prerequisites are not provisioned."
            return base

        base["available"] = True
        base["code"] = "ENGINE_RUNTIME_READY"
        base["missing"] = []
        if m_spec.get("is_test_double"):
            base["executionMode"] = "synthetic-test-double"
            base["fixture"] = True
            base["reason"] = "TEST DOUBLE ONLY: synthetic fixture script (NOT official CLI) running inside verified bwrap OS sandbox. Enabled only in test configuration."
        elif m_spec.get("ccClone"):
            base.update(executionMode="cc-clone", fixture=False,
                        reason=f"cc-clone {PINNED_VERSIONS[engine]} verified in the Cove sandbox.")
        else:
            base["executionMode"] = "official-cli"
            base["fixture"] = False
            base["reason"] = f"Official pinned CLI (version {PINNED_VERSIONS[engine]}, SHA-256 verified, --version and --help contract verified inside bwrap) and OS sandbox are ready."
        return base

    # ---------------- Coding runtime execution ----------------

    def _build_round_spec(
        self,
        *,
        engine: str,
        manifest_spec: dict[str, Any],
        route_model: str,
        prompt: str,
        max_turns: int,
        timeout_seconds: float,
        spec_path: Path,
    ) -> tuple[list[str], dict[str, str]]:
        bin_path = manifest_spec["binaryInSandbox"]
        is_js = bin_path.endswith(".js")
        is_py = bin_path.endswith(".py")
        help_text = getattr(self, "_help_text_cache", {}).get(manifest_spec["cliDir"] + "|" + manifest_spec["binaryInSandbox"])
        if engine == "claude" and manifest_spec.get("ccClone"):
            cli_argv = [*CC_NODE, bin_path, "--run", route_model, str(max(1, min(12, int(max_turns)))), prompt]
            env_extra = {"COVE_RELAY": f"http://127.0.0.1:{RELAY_PORT_TOKEN}"}
        elif engine == "claude" and self.allow_test_double and manifest_spec.get("is_test_double"):
            cli_argv = build_claude_argv(
                cli_bin=bin_path,
                route_model=route_model,
                prompt=prompt,
                max_turns=max_turns,
                workdir="/workspace",
                help_text=help_text,
            )
            env_extra = build_claude_env(f"http://127.0.0.1:{RELAY_PORT_TOKEN}")
            # Remove empty ANTHROPIC_MODEL so nothing overrides --model unexpectedly
            env_extra.pop("ANTHROPIC_MODEL", None)
        elif engine == "codex":
            cli_argv = build_codex_argv(
                cli_bin=bin_path,
                route_model=route_model,
                prompt=prompt,
                gateway_base_url=f"http://127.0.0.1:{RELAY_PORT_TOKEN}",
                workdir="/workspace",
                help_text=help_text,
            )
            env_extra = build_codex_env()
        elif engine == "opencode":
            cli_argv = build_opencode_argv(bin_path, prompt)
            env_extra = {"OPENCODE_API_KEY": "cove-local-relay-placeholder", "XDG_CONFIG_HOME": "/tmp/home/.config",
                         "XDG_DATA_HOME": "/tmp/home/.local/share", "XDG_CACHE_HOME": "/tmp/home/.cache",
                         "COVE_OPENCODE_CONFIG": json.dumps(build_opencode_config(route_model, f"http://127.0.0.1:{RELAY_PORT_TOKEN}"))}
        elif engine == "antigravity":
            cli_argv = build_antigravity_argv(bin_path, route_model, prompt)
            env_extra = {"GEMINI_API_KEY": "cove-local-relay-placeholder",
                         "GOOGLE_GEMINI_BASE_URL": f"http://127.0.0.1:{RELAY_PORT_TOKEN}"}
        else:
            raise ValueError(f"Unsupported official CLI engine: {engine}")

        # Use explicit runtime interpreter for .js / .py entrypoints; native ELF runs directly.
        if is_js:
            argv = ["/usr/bin/node", *cli_argv]
        elif is_py:
            argv = ["/usr/bin/python3", *cli_argv]
        else:
            argv = cli_argv

        spec = {
            "engine": engine,
            "argv": argv,
            "env_extra": env_extra,
            "timeout_seconds": float(timeout_seconds),
            "workdir": "/workspace",
        }
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        os.chmod(spec_path, 0o600)
        return argv, env_extra

    async def run_engine_job(
        self,
        *,
        engine: str,
        route_model: str,
        prompt: str,
        workspace_dir: str | Path,
        run_root: str | Path,
        upstream_base_url: str,
        gateway_token: str,
        validate_route_fn: Callable[..., Any],
        free_handoff_models: list[str] | None = None,
        max_handoffs: int = 2,
        max_turns: int = 20,
        timeout_seconds: float = 600.0,
        save_checkpoint_cb: Callable[[str, dict[str, Any]], str] | None = None,
        publish_cb: Callable[[dict[str, Any]], None] | None = None,
        is_stop_requested: Callable[[], bool] | None = None,
        register_proc: Callable[[Any | None], None] | None = None,
        host_diagnostics: bool = False,
    ) -> dict[str, Any]:
        """Execute the selected runtime with checkpointed free-only quota/rate-limit handoff.

        Returns dict: ``{'ok': bool, 'final': dict|None, 'error': dict|None, 'handoffs': list}``
        Workspace changes are always collected back into ``workspace_dir`` before checkpoints
        are saved and before any next handoff round stages files.
        """
        ws_dir = Path(workspace_dir)
        run_root_p = Path(run_root)
        run_root_p.mkdir(parents=True, exist_ok=True)

        status = self.provisioning_status(engine, verify_runtime=True)
        if not status.get("available"):
            return {
                "ok": False,
                "final": None,
                "handoffs": [],
                "error": {
                    "code": status.get("code") or "CLI_ENGINE_UNPROVISIONED",
                    "message": status.get("reason") or "Coding runtime runtime is not provisioned.",
                    "failure_kind": "eligibility",
                },
            }
        execution_mode = status.get("executionMode") or ("cc-clone" if engine == "claude" else "official-cli")
        clone = execution_mode == "cc-clone"
        if clone:
            timeout_seconds = min(600, timeout_seconds)
            max_handoffs = min(2, max_handoffs)
        is_fixture = bool(status.get("fixture"))

        m_spec, _, m_reason = self._resolve_manifest(engine)
        if m_spec is None:
            return {
                "ok": False,
                "final": None,
                "handoffs": [],
                "error": {"code": "CLI_BINARY_NOT_PROVISIONED", "message": m_reason or "CLI manifest unavailable.", "failure_kind": "eligibility"},
            }

        attempted_models: list[str] = []
        handoffs: list[dict[str, Any]] = []
        broker_summaries: list[dict[str, Any]] = []
        all_events_published: list[dict[str, Any]] = []

        # Build verified free-only candidate chain starting with requested route.
        raw_chain = [route_model, *(free_handoff_models or [])]
        seen: set[str] = set()
        candidates: list[str] = []
        for cand in raw_chain:
            cand_s = str(cand or "").strip()
            if cand_s and cand_s not in seen:
                seen.add(cand_s)
                candidates.append(cand_s)

        async def check_eligible(cand_model: str) -> tuple[bool, str]:
            if clone and not cand_model.startswith("cove:model:"):
                return False, "cc-clone requires an eligible free Code model or combo."
            res = validate_route_fn(engine, cand_model)
            if inspect.isawaitable(res):
                res = await res
            if not isinstance(res, dict) or not res.get("ok"):
                reason = (res or {}).get("reason") or (res or {}).get("message") or "Route not eligible for free-only engine execution."
                return False, str(reason)
            if clone and (res.get("ok") is not True or res.get("engine") != "claude"
                          or res.get("routeKind") != "model" or res.get("model") != cand_model):
                return False, "FCC did not verify the exact cc-clone Code model."
            return True, ""

        current_idx = 0
        last_error: dict[str, Any] | None = None
        emitted_text_accum = ""

        while current_idx < len(candidates):
            if is_stop_requested and is_stop_requested():
                return {"ok": False, "stopped": True, "final": None, "error": None, "handoffs": handoffs}

            cur_model = candidates[current_idx]
            eligible, why_not = await check_eligible(cur_model)
            if not eligible:
                # Never attempt a non-free or ineligible target — skip it without running a process.
                last_error = {
                    "code": "HANDOFF_TARGET_INELIGIBLE",
                    "message": f"Free route candidate '{cur_model}' skipped by eligibility policy: {why_not}",
                    "failure_kind": "eligibility",
                }
                current_idx += 1
                continue

            if cur_model not in attempted_models:
                attempted_models.append(cur_model)

            round_no = len(handoffs) + 1
            round_dir = run_root_p / f"round-{round_no}"
            round_dir.mkdir(parents=True, exist_ok=True)
            stage_dir = round_dir / "staged-workspace"
            stage_info = stage_workspace_files(ws_dir, stage_dir)

            if handoffs and stage_info["skipped"]:
                last_error = {"code": "HANDOFF_STAGE_INCOMPLETE", "failure_kind": "internal",
                              "message": "Workspace could not be staged in full. Checkpoint retained."}
                break

            round_prompt = prompt
            if handoffs:
                last_h = handoffs[-1]
                round_prompt = (
                    "[Cove checkpointed free-only handoff] The previous free model route "
                    f"'{last_h['fromModel']}' was unavailable ({last_h['reason']}). Work completed so far is saved in the "
                    f"workspace (checkpoint {last_h.get('checkpointRev')}). Continue the original task from the saved "
                    "workspace files without redoing finished work. Never request paid models.\n\n"
                    f"Original task:\n{prompt}"
                )

            diagnostics = host_diagnostics is True and not is_fixture and not clone
            if diagnostics:
                round_prompt = PROMPT_INSTRUCTIONS + '\n\n' + round_prompt

            # Choose effective --model arg: route_model must be acceptable as Cove model ID.
            sock_path = str(round_dir / "gateway.sock")
            broker = ScopedGatewayBroker(
                sock_path,
                upstream_base_url=upstream_base_url,
                gateway_token=gateway_token,
                require_job_bearer=False,
                allowed_models={cur_model},
                engine_header=engine,
                max_requests=12 if clone else 600,
                clone_only=clone,
            )
            spec_path = round_dir / "sandbox-task.json"
            self._build_round_spec(
                engine=engine,
                manifest_spec=m_spec,
                route_model=cur_model,
                prompt=round_prompt,
                max_turns=max_turns,
                timeout_seconds=timeout_seconds,
                spec_path=spec_path,
            )
            if publish_cb:
                publish_cb({
                    "type": "cli_round_start",
                    "engine": engine,
                    "routeModel": cur_model,
                    "round": round_no,
                    "executionMode": execution_mode,
                    "fixture": is_fixture,
                })

            private_dir = None
            proc = None
            stdout_lines: list[dict[str, Any]] = []
            stderr_tail = ""
            rc: int | None = None
            timed_out = False

            async def _drain_stderr(stream: asyncio.StreamReader) -> bytes:
                chunks: list[bytes] = []
                total = 0
                while True:
                    data = await stream.read(8192)
                    if not data:
                        break
                    chunks.append(data)
                    total += len(data)
                    if total > 65536:
                        chunks = chunks[-16:]
                return b"".join(chunks)[-32000:]

            try:
                diagnostics_binds = []
                if diagnostics:
                    stopped = is_stop_requested or (lambda: False)
                    readings = await collect(stopped)
                    if stopped():
                        return {"ok": False, "stopped": True, "handoffs": handoffs}
                    if "commands" not in readings:
                        return {"ok": False, "error": {"code": "HOST_DIAGNOSTICS_DISABLED",
                                "message": "Host diagnostics are unavailable.", "failure_kind": "eligibility"},
                                "handoffs": handoffs}
                    private_dir = tempfile.TemporaryDirectory(prefix="metrics-", dir=round_dir)
                    diagnostics_binds = prepare_bindings(Path(private_dir.name), readings)
                bwrap_argv = build_bwrap_argv(
                    stage_dir=stage_dir,
                    spec_path=spec_path,
                    cli_dir=m_spec["cliDir"],
                    unix_sock_path=sock_path,
                    run_dir=round_dir,
                    extra_ro_binds=diagnostics_binds,
                )
                broker.start()
                proc = await asyncio.create_subprocess_exec(
                    *bwrap_argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                )
                if proc.stdin is not None:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass
                if register_proc:
                    register_proc(proc)

                stderr_task = asyncio.create_task(_drain_stderr(proc.stderr))  # type: ignore[arg-type]
                loop = asyncio.get_running_loop()
                deadline = loop.time() + timeout_seconds + 15.0

                parse_line = {"claude": parse_claude_line, "codex": parse_codex_line, "opencode": parse_opencode_line, "antigravity": parse_antigravity_line}[engine]
                while True:
                    rem = deadline - loop.time()
                    if rem <= 0:
                        timed_out = True
                        break
                    try:
                        line_b = await asyncio.wait_for(proc.stdout.readline(), timeout=min(rem, 10.0))  # type: ignore[union-attr]
                    except asyncio.TimeoutError:
                        if proc.returncode is not None:
                            break
                        continue
                    if not line_b:
                        break
                    text_line = line_b.decode("utf-8", errors="replace")
                    parsed_evs = parse_line(text_line)
                    for ev in parsed_evs:
                        stdout_lines.append(ev)
                        # Forward deltas, tools and meta for live UI updates; avoid re-forwarding raw cli_result/cli_error here.
                        if ev.get("type") in ("delta", "tool", "meta") and publish_cb:
                            publish_cb(ev)

                if timed_out:
                    proc.kill()
                try:
                    rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    proc.kill()
                    rc = await proc.wait()
                err_bytes = await stderr_task
                stderr_tail = err_bytes.decode("utf-8", errors="replace")
            except Exception as exc:
                last_error = {
                    "code": "CLI_SANDBOX_SPAWN_FAILED",
                    "message": f"Failed to launch sandboxed official CLI ({type(exc).__name__}: {str(exc)[:200]}).",
                    "failure_kind": "internal",
                }
            finally:
                try:
                    broker.stop()
                    if register_proc:
                        register_proc(None)
                    if proc is not None and proc.returncode is None:
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=3.0)
                        except Exception:
                            pass
                finally:
                    if private_dir is not None:
                        private_dir.cleanup()

            # Always collect workspace outputs back before checkpointing or next round.
            collected = collect_workspace_files(stage_dir, ws_dir, stage_info["stagedSet"])
            broker_sum = broker.summary()
            broker_summaries.append(broker_sum)
            try:
                spec_path.unlink(missing_ok=True)
            except OSError:
                pass

            if last_error is not None and rc is None:
                break

            if is_stop_requested and is_stop_requested():
                return {"ok": False, "stopped": True, "final": None, "error": None, "handoffs": handoffs}

            if timed_out:
                last_error = {
                    "code": "CLI_ROUND_TIMEOUT",
                    "message": f"Coding runtime exceeded the {int(timeout_seconds)}s round wall-clock timeout and the OS sandbox was terminated.",
                    "failure_kind": "transport",
                    "served_model": (broker_sum["servedModels"][-1] if broker_sum["servedModels"] else None),
                }
                break

            outcome = normalize_cli_events(engine, stdout_lines, model_requested=cur_model, returncode=rc)
            observed = broker_sum.get("upstreamStatuses") or []
            if clone and collected["skipped"]:
                outcome.update(ok=False, failure_kind="internal", code="CC_CLONE_COPYBACK_INCOMPLETE",
                               message="Some workspace outputs were rejected. Check paths and file sizes.")
            if clone and outcome["ok"] and (rc != 0 or not broker_sum["servedModels"]
                    or outcome.get("cli_version") != PINNED_VERSIONS["claude"]):
                outcome.update(ok=False, failure_kind="transport", code="CC_CLONE_UNCONFIRMED",
                               message="Missing confirmed cc-clone completion or serving model.")
            if clone and any(block.get("code") == "CC_CLONE_MODEL_UNCONFIRMED"
                             for block in broker_sum.get("recentBlocks", [])):
                outcome.update(ok=False, failure_kind="eligibility", code="CC_CLONE_MODEL_UNCONFIRMED",
                               message="FCC did not confirm the exact selected model. No tool call was accepted from that reply.")
            if outcome["ok"] and not is_fixture and (not observed or not 200 <= observed[-1] < 300):
                outcome.update(ok=False, failure_kind="transport", code="CLI_UNCONFIRMED_RESPONSE",
                               message="The CLI ended without a successful final gateway response.")
            if outcome["ok"]:
                # Verify with broker what model FCC actually served (if gateway calls were made).
                served_actual = (broker_sum["servedModels"][-1] if broker_sum["servedModels"] else None)
                if is_fixture and served_actual is None:
                    served_actual = outcome.get("served_model")
                final_payload = {
                    "type": "done",
                    "engine": engine,
                    "model_requested": route_model,
                    "served_model": served_actual,
                    "cli_reported_model": outcome.get("served_model"),
                    "cli_models_used": outcome.get("models_used") or [],
                    "cli_version": outcome.get("cli_version") or (PINNED_VERSIONS[engine] if engine in RELEASE_EXPECTATIONS else None),
                    "text": outcome.get("text") or "",
                    "tools": outcome.get("tools") or [],
                    "usage": outcome.get("usage") or {},
                    "handoffs": handoffs,
                    "attempted_models": attempted_models,
                    "executionMode": execution_mode,
                    "fixture": is_fixture,
                    "broker": broker_sum,
                }
                return {"ok": True, "final": final_payload, "error": None, "handoffs": handoffs}

            # Failure path — check if quota/rate-limit eligible for free-only handoff.
            kind = str(outcome.get("failure_kind") or "model_defect")
            err_payload = {
                "code": outcome.get("code") or "CLI_EXECUTION_FAILED",
                "message": outcome.get("message") or "Coding runtime did not complete the task.",
                "failure_kind": kind,
                "text_so_far": outcome.get("text_so_far") or "",
                "tools": outcome.get("tools") or [],
                "served_model": None,
                "attempted_models": attempted_models,
                "executionMode": execution_mode,
                "fixture": is_fixture,
            }
            if outcome.get("incomplete_reason"):
                err_payload["incomplete_reason"] = str(outcome["incomplete_reason"])[:64]
            if isinstance(outcome.get("usage"), dict) and outcome["usage"]:
                err_payload["usage"] = outcome["usage"]
            if stderr_tail.strip():
                err_payload["stderrTail"] = stderr_tail.strip()[-2000:]
            last_error = err_payload

            if kind not in {"quota", "auth", "eligibility", "internal", "stopped"} and stderr_tail.strip():
                stderr_kind, stderr_code = classify_failure_text(stderr_tail)
                if stderr_kind == "quota":
                    kind = "quota"
                    err_payload.update(failure_kind=kind, code=stderr_code)

            # A tool may print "quota" or "429". Only the broker has evidence
            # of a failed inference request. A local 502 has no HTTP provenance.
            statuses = broker_sum.get("upstreamStatuses") or []
            last_status = statuses[-1] if statuses else None
            retryable = last_status in {408, 429, 500, 502, 503, 504}
            if retryable and kind not in {"auth", "eligibility", "internal", "stopped"}:
                kind = "quota" if last_status == 429 else "transport"
                err_payload.update(failure_kind=kind, code=f"FREE_ROUTE_HTTP_{last_status}")
            else:
                retryable = is_fixture and not statuses and kind == "quota"
            remaining_handoffs = max_handoffs - len(handoffs)
            chosen_next_idx: int | None = None
            if retryable and remaining_handoffs > 0:
                for j in range(current_idx + 1, len(candidates)):
                    next_ok, _ = await check_eligible(candidates[j])
                    if next_ok:
                        chosen_next_idx = j
                        break
            if chosen_next_idx is not None:
                next_model = candidates[chosen_next_idx]
                cp_rev = ""
                if save_checkpoint_cb and not collected["skipped"] and not stage_info["skipped"]:
                    try:
                        cp_rev = save_checkpoint_cb(f"{kind}-handoff-{len(handoffs) + 1}", {
                            "engine": engine,
                            "fromModel": cur_model,
                            "toModel": next_model,
                            "reason": kind,
                        })
                    except Exception:
                        cp_rev = ""
                if not cp_rev:
                    err_payload.update({
                        "code": "HANDOFF_CHECKPOINT_FAILED",
                        "message": "The next free route was not started because a verified checkpoint could not be saved.",
                        "handoffs": handoffs,
                    })
                    return {"ok": False, "final": None, "error": err_payload, "handoffs": handoffs}
                h_entry = {
                    "fromModel": cur_model,
                    "toModel": next_model,
                    "reason": kind,
                    "httpStatus": last_status,
                    "checkpointRev": cp_rev,
                    "round": len(handoffs) + 1,
                    "time": time.time(),
                    "engine": engine,
                }
                handoffs.append(h_entry)
                if publish_cb:
                    publish_cb({"type": "handoff", **h_entry})
                current_idx = chosen_next_idx
                continue

            # Non-quota failure or handoff budget exhausted.
            err_payload["handoffs"] = handoffs
            return {"ok": False, "final": None, "error": err_payload, "handoffs": handoffs}

        return {
            "ok": False,
            "final": None,
            "error": last_error or {
                "code": "CLI_NO_ELIGIBLE_ROUTE",
                "message": "No free-only route in the explicit candidate chain passed engine/model eligibility.",
                "failure_kind": "eligibility",
            },
            "handoffs": handoffs,
        }
