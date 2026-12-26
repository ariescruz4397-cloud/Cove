"""Pure-stdlib offline tests for Cove review improvements and Codex diagnosis.

Run with zero third-party packages:
    python3 -m unittest -v open-webui/backend/tests/cove/test_cove_review_stdlib.py
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest

REPO_ROOT = Path(__file__).resolve().parents[4]
OWUI_COVE_DIR = REPO_ROOT / "open-webui" / "backend" / "open_webui" / "cove"
OWUI_ROUTER = REPO_ROOT / "open-webui" / "backend" / "open_webui" / "routers" / "cove.py"
FCC_COVE_DIR = REPO_ROOT / "fcc" / "src" / "free_claude_code" / "cove"
FCC_ROUTES = REPO_ROOT / "fcc" / "src" / "free_claude_code" / "api" / "cove_routes.py"

sys.path.insert(0, str(OWUI_COVE_DIR))

import cli_spec  # noqa: E402
import paths as cove_paths  # noqa: E402
import workbuddy_experimental as wb  # noqa: E402


def _load_owui_store_module():
    """Load store.py in isolation by registering a minimal package namespace."""
    pkg_name = "_cove_stdlib_test_pkg"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(OWUI_COVE_DIR)]
    sys.modules[pkg_name] = pkg
    paths_spec = importlib.util.spec_from_file_location(f"{pkg_name}.paths", OWUI_COVE_DIR / "paths.py")
    paths_mod = importlib.util.module_from_spec(paths_spec)
    sys.modules[f"{pkg_name}.paths"] = paths_mod
    paths_spec.loader.exec_module(paths_mod)

    store_spec = importlib.util.spec_from_file_location(f"{pkg_name}.store", OWUI_COVE_DIR / "store.py")
    store_mod = importlib.util.module_from_spec(store_spec)
    sys.modules[f"{pkg_name}.store"] = store_mod
    store_spec.loader.exec_module(store_mod)
    return store_mod


store_mod = _load_owui_store_module()


class TestCodexOfflineDiagnosis(unittest.TestCase):
    def test_codex_max_output_tokens_incomplete_events(self):
        # Case 1: response.incomplete SSE-style JSONL
        evs1 = cli_spec.parse_codex_line(json.dumps({
            "type": "response.incomplete",
            "response": {"incomplete_details": {"reason": "max_output_tokens"}},
        }))
        out1 = cli_spec.normalize_cli_events("codex", evs1, model_requested="cove:model:cf/@cf/openai/gpt-oss-20b", returncode=0)
        self.assertFalse(out1["ok"])
        self.assertEqual(out1["failure_kind"], "token_limit")
        self.assertEqual(out1["code"], "CLI_OUTPUT_TOKEN_LIMIT")
        self.assertIn("output token limit", out1["message"])

        # Case 2: turn.incomplete
        evs2 = cli_spec.parse_codex_line(json.dumps({
            "type": "turn.incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
        }))
        out2 = cli_spec.normalize_cli_events("codex", evs2, model_requested="m", returncode=1)
        self.assertFalse(out2["ok"])
        self.assertEqual(out2["failure_kind"], "token_limit")

        # Case 3: turn.completed carrying incomplete_details
        evs3 = cli_spec.parse_codex_line(json.dumps({
            "type": "turn.completed",
            "incomplete_details": {"reason": "max_output_tokens"},
        }))
        out3 = cli_spec.normalize_cli_events("codex", evs3, model_requested="m", returncode=0)
        self.assertFalse(out3["ok"])
        self.assertEqual(out3["code"], "CLI_OUTPUT_TOKEN_LIMIT")

        # Case 4: content_filter incomplete
        evs4 = cli_spec.parse_codex_line(json.dumps({
            "type": "turn.incomplete",
            "incomplete_details": {"reason": "content_filter"},
        }))
        out4 = cli_spec.normalize_cli_events("codex", evs4, model_requested="m", returncode=0)
        self.assertFalse(out4["ok"])
        self.assertEqual(out4["code"], "CLI_CONTENT_FILTER")

    def test_codex_empty_turn_completed_rejected(self):
        events = [
            *cli_spec.parse_codex_line(json.dumps({"type": "thread.started", "thread_id": "t1"})),
            *cli_spec.parse_codex_line(json.dumps({"type": "turn.completed", "usage": {"output_tokens": 0}})),
        ]
        out = cli_spec.normalize_cli_events("codex", events, model_requested="m", returncode=0)
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "CLI_EMPTY_TURN")
        self.assertEqual(out["failure_kind"], "token_limit")

    def test_codex_file_change_variants_and_marker_flow(self):
        lines = [
            json.dumps({"type": "thread.started", "thread_id": "th-fix"}),
            json.dumps({"type": "item.completed", "item": {"id": "fc1", "type": "file_change", "path": "cove-cli-check.txt", "status": "completed"}}),
            json.dumps({"type": "item.completed", "item": {"id": "fc2", "type": "patch_apply", "changes": [{"file_path": "index.html"}], "status": "completed"}}),
            json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "Created cove-cli-check.txt"}}),
            json.dumps({"type": "turn.completed", "usage": {"output_tokens": 42}}),
        ]
        events = [e for line in lines for e in cli_spec.parse_codex_line(line)]
        out = cli_spec.normalize_cli_events("codex", events, model_requested="cove:model:free", returncode=0)
        self.assertTrue(out["ok"])
        details = [t["detail"] for t in out["tools"]]
        self.assertIn("cove-cli-check.txt", details)
        self.assertIn("index.html", details)
        self.assertIn("Created cove-cli-check.txt", out["live_text"])

    def test_codex_in_progress_and_completed_tool_events_merge(self):
        lines = [
            json.dumps({"type": "item.started", "item": {"id": "item_1", "type": "command_execution", "command": "printf COVE-CLI-OK > cove-cli-check.txt", "status": "in_progress"}}),
            json.dumps({"type": "item.completed", "item": {"id": "item_1", "type": "command_execution", "command": "printf COVE-CLI-OK > cove-cli-check.txt", "status": "failed", "exit_code": 1}}),
            json.dumps({"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": "Done"}}),
            json.dumps({"type": "turn.completed", "usage": {"output_tokens": 15}}),
        ]
        events = [e for line in lines for e in cli_spec.parse_codex_line(line)]
        out = cli_spec.normalize_cli_events("codex", events, model_requested="m", returncode=0)
        self.assertTrue(out["ok"])
        self.assertEqual(len(out["tools"]), 1)
        self.assertEqual(out["tools"][0]["status"], "failed")
        self.assertTrue(out["tools"][0]["failed"])

    def test_failure_taxonomy_distinguishes_token_limit(self):
        self.assertEqual(cli_spec.classify_failure_text("max_output_tokens exceeded"), ("token_limit", "CLI_OUTPUT_TOKEN_LIMIT"))
        self.assertEqual(cli_spec.classify_failure_text("429 rate limit"), ("quota", "CLI_QUOTA_OR_RATE_LIMIT"))
        self.assertEqual(cli_spec.classify_failure_text("401 unauthorized"), ("auth", "CLI_AUTH_FAILED"))
        self.assertEqual(cli_spec.classify_failure_text("connection reset"), ("transport", "CLI_TRANSPORT_ERROR"))
        self.assertEqual(cli_spec.classify_failure_text("syntax error in output"), ("model_defect", "CLI_EXECUTION_FAILED"))


class TestWorkspaceStoreHardening(unittest.TestCase):
    def test_checkpoint_streaming_hash_and_fast_diff_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = store_mod.CoveWorkspaceStore(Path(tmp))
            proj = store.create_project("user1", title="Demo", mode="code", engine="claude", profile="cove:model:x:free")
            pid = proj["id"]
            ws = store.workspace_dir("user1", pid)
            (ws / "app.js").write_bytes(b"console.log('v1');\n")
            (ws / ".env").write_text("SECRET=no\n", encoding="utf-8")
            (ws / "bin.dat").write_bytes(b"hello\x00world")
            (ws / "big.txt").write_bytes(b"a" * 205_000)

            cp = store.save_checkpoint("user1", pid, "initial")
            rev = cp["summary"]["rev"]
            expected_sha = hashlib.sha256(b"console.log('v1');\n").hexdigest()
            manifest_entry = next(f for f in cp["manifest"]["files"] if f["name"] == "app.js")
            self.assertEqual(manifest_entry["sha256"], expected_sha)
            self.assertEqual(manifest_entry["size"], len(b"console.log('v1');\n"))
            # .env must be excluded from checkpoint and fast file count
            self.assertFalse(any(f["name"] == ".env" for f in cp["manifest"]["files"]))
            listed = store.list_projects("user1", mode="code")
            self.assertEqual(listed[0]["fileCount"], 3)

            # Fast checkpoint file read for diffs
            text, size = store.read_checkpoint_file_text("user1", pid, rev, "app.js")
            self.assertEqual(text, "console.log('v1');\n")
            self.assertEqual(size, len(b"console.log('v1');\n"))

            # Reject binary, oversized, traversal, 'current', empty rev, and .env
            with self.assertRaises(ValueError):
                store.read_checkpoint_file_text("user1", pid, "current", "app.js")
            with self.assertRaises(ValueError):
                store.read_checkpoint_file_text("user1", pid, "", "app.js")
            with self.assertRaises(ValueError):
                store.read_checkpoint_file_text("user1", pid, rev, "bin.dat")
            with self.assertRaises(ValueError):
                store.read_checkpoint_file_text("user1", pid, rev, "big.txt")
            with self.assertRaises(ValueError):
                store.read_checkpoint_file_text("user1", pid, rev, "../../state.json")
            with self.assertRaises(ValueError):
                store.read_checkpoint_file_text("user1", pid, rev, ".env")

    def test_job_ledger_pruning_keeps_running_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = store_mod.CoveWorkspaceStore(Path(tmp))
            # Insert 1005 jobs: 1 running, 1004 completed
            store.begin_operation("op-running", "job-running", "h0", "code", "p1", "u1")
            for i in range(1004):
                jid = f"job-{i}"
                store.begin_operation(f"op-{i}", jid, f"h-{i}", "chat", "p1", "u1")
                store.update_job_record(jid, {"status": "completed"})
            store.begin_operation("op-trigger", "job-trigger", "ht", "chat", "p1", "u1")
            self.assertLessEqual(len(store._state["jobs"]), 1000)
            self.assertIn("job-running", store._state["jobs"])


class TestWorkBuddyOptionalAdapterAndReusablePatterns(unittest.TestCase):
    def test_disabled_by_default_and_not_wired_into_prod_engines(self):
        orig = os.environ.pop(wb.WORKBUDDY_ENV_OPT_IN, None)
        try:
            self.assertFalse(wb.is_workbuddy_test_enabled())
            summary = wb.workbuddy_readiness_summary()
            self.assertFalse(summary["enabled"])
            self.assertFalse(summary["available"])
            self.assertTrue(summary["optional"])
            self.assertTrue(summary["testOnly"])
        finally:
            if orig is not None:
                os.environ[wb.WORKBUDDY_ENV_OPT_IN] = orig
        # Confirm WorkBuddy is NOT added to production COVE_ENGINES
        cfg_src = (OWUI_COVE_DIR / "config.py").read_text(encoding="utf-8")
        self.assertNotIn("workbuddy", cfg_src.lower())

    def test_kimi_pin_validation_and_restrictive_argv(self):
        self.assertEqual(wb.validate_kimi_model_pin("kimi-k2.5"), "kimi-k2.5")
        self.assertEqual(wb.validate_kimi_model_pin("moonshotai/kimi-k3.2-flash"), "moonshotai/kimi-k3.2-flash")
        for bad in ("", "auto", "default", "sonnet", "opus", "kimi", "gpt-5", "kimi bad id"):
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                wb.validate_kimi_model_pin(bad)
        argv = wb.build_workbuddy_argv(
            cli_bin="/restricted/codebuddy",
            pinned_model="kimi-k2.5",
            prompt="Create cove-cli-check.txt",
        )
        self.assertIn("--print", argv)
        self.assertIn("--output-format", argv)
        self.assertIn("stream-json", argv)
        self.assertIn("--no-session-persistence", argv)
        self.assertIn("WebSearch,WebFetch,mcp__*", argv)
        self.assertNotIn("-y", argv)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
        idx = argv.index("--model")
        self.assertEqual(argv[idx + 1], "kimi-k2.5")

    def test_mock_stream_json_round_trip_and_credit_tracking(self):
        lines = [
            json.dumps({"type": "system", "subtype": "init", "model": "kimi-k2.5", "claude_code_version": "mock-1.0"}),
            json.dumps({"type": "assistant", "message": {"id": "m1", "content": [{"type": "tool_use", "id": "t1", "name": "Write", "input": {"file_path": "cove-cli-check.txt"}}]}}),
            json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": False}]}}),
            json.dumps({"type": "usage_update", "subtype": "snapshot", "credits": 1, "usage": {"input_tokens": 50, "output_tokens": 12}}),
            json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "COVE-CLI-OK written", "modelUsage": {"kimi-k2.5": {"outputTokens": 12}}}),
        ]
        events = [e for line in lines for e in wb.parse_workbuddy_line(line)]
        out = wb.normalize_workbuddy_events(events, pinned_model="kimi-k2.5", returncode=0)
        self.assertTrue(out["ok"])
        self.assertTrue(out["model_exact_match"])
        self.assertEqual(len(out["usage_updates"]), 1)
        self.assertEqual(out["usage_updates"][0]["credits"], 1)
        self.assertEqual(len(out["tools"]), 1)
        self.assertEqual(out["tools"][0]["status"], "done")

    def test_model_substitution_and_credit_exhaustion_fail_closed(self):
        sub_lines = [
            json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "hi", "modelUsage": {"gpt-5": {}}}),
        ]
        sub_evs = [e for line in sub_lines for e in wb.parse_workbuddy_line(line)]
        out_sub = wb.normalize_workbuddy_events(sub_evs, pinned_model="kimi-k2.5", returncode=0)
        self.assertFalse(out_sub["ok"])
        self.assertEqual(out_sub["code"], "WORKBUDDY_MODEL_SUBSTITUTED")

        cred_lines = [
            json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "Insufficient credits remaining in free allowance"}),
        ]
        cred_evs = [e for line in cred_lines for e in wb.parse_workbuddy_line(line)]
        out_cred = wb.normalize_workbuddy_events(cred_evs, pinned_model="kimi-k2.5", returncode=1)
        self.assertFalse(out_cred["ok"])
        self.assertEqual(out_cred["failure_kind"], "quota")

    def test_reusable_credit_classification_and_tool_detail_across_engines(self):
        self.assertEqual(cli_spec.classify_failure_text("Out of credits for this cycle"), ("quota", "CLI_QUOTA_OR_RATE_LIMIT"))
        oc = cli_spec.parse_opencode_line(json.dumps({"type": "tool_use", "part": {"id": "o1", "tool": "write", "state": {"status": "completed", "input": {"filePath": "app.js"}}}}))
        self.assertEqual(oc[0]["detail"], "app.js")
        ag = cli_spec.parse_antigravity_line(json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "step_index": 3, "tool_name": "write_file", "state": "DONE", "tool_info": {"parameters": {"Path": "index.html"}}}}))
        self.assertEqual(ag[0]["detail"], "index.html")


class TestStaticWiringAndSecurityInvariants(unittest.TestCase):
    def test_fcc_execute_responses_validates_engine_route(self):
        src = (FCC_COVE_DIR / "service.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        found = False
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "execute_responses":
                calls = [
                    ast.unparse(n.func)
                    for n in ast.walk(node)
                    if isinstance(n, ast.Call)
                ]
                self.assertIn("self.validate_engine_route", calls)
                found = True
        self.assertTrue(found, "execute_responses method not found")

    def test_fcc_quotas_does_not_hardcode_other_deployment_path(self):
        src = (FCC_COVE_DIR / "quotas.py").read_text(encoding="utf-8")
        self.assertNotIn("/opt/cove-integrated-staging-20261224", src)
        self.assertIn("COVE_QUOTA_READINGS_PATH", src)

    def test_fcc_policy_engine_error_lists_all_supported_engines(self):
        src = (FCC_COVE_DIR / "policy.py").read_text(encoding="utf-8")
        self.assertNotIn("is not one of chat, claude, codex.", src)
        self.assertIn("COVE_GUARDED_RELAY_BASE_URL", src)
        self.assertIn('COVE_LIVE_PROVIDERS', src)
        self.assertIn('if live_enabled else ""', src)

    def test_owui_service_fixes_stream_timeout_and_prunes_jobs(self):
        src = (OWUI_COVE_DIR / "service.py").read_text(encoding="utf-8")
        self.assertNotIn("(last_activity if js.status != 'running' else now)", src)
        self.assertIn("started_at = asyncio.get_event_loop().time()", src)
        self.assertIn("self._prune_finished_jobs()", src)
        self.assertNotIn("or run_python to inspect", src)

    def test_owui_router_exposes_checkpoint_file_and_avoids_stale_hashes(self):
        src = OWUI_ROUTER.read_text(encoding="utf-8")
        self.assertIn("/projects/checkpoint-file", src)
        self.assertIn("cove_sandbox_timeout()", src)
        self.assertNotIn("7ac42fb426c2a488036ff965f074b70a1710ab79", src)
        self.assertNotIn("dd63cdd5ee1124ca10ac73bdea8fae7744dc5be5", src)

    def test_fcc_status_route_defines_routing_before_connections(self):
        src = FCC_ROUTES.read_text(encoding="utf-8")
        self.assertIn("routing = cove.routing_payload(services)", src)
        self.assertLess(
            src.index("routing = cove.routing_payload(services)"),
            src.index('connections = routing.get("connections")'),
        )

    def test_no_leftover_kimi_original_files(self):
        leftovers = [
            *list(FCC_COVE_DIR.glob("*.kimi-original")),
            *list(OWUI_COVE_DIR.glob("*.kimi-original")),
        ]
        self.assertEqual(leftovers, [])




class TestCodexDiagnosticsAndClassification(unittest.TestCase):
    def test_classify_failure_text_word_boundaries(self):
        import cli_spec; classify_failure_text = cli_spec.classify_failure_text

        kind, code = classify_failure_text("upstream error on port 1429 at line 4012")
        self.assertNotEqual(kind, "quota")
        self.assertNotEqual(kind, "auth")
        self.assertEqual(classify_failure_text("HTTP 429 Too Many Requests"), ("quota", "CLI_QUOTA_OR_RATE_LIMIT"))
        self.assertEqual(classify_failure_text("HTTP 401 Unauthorized"), ("auth", "CLI_AUTH_FAILED"))

    def test_codex_incomplete_preserves_sanitized_usage_metadata(self):
        import json
        import cli_spec; normalize_cli_events = cli_spec.normalize_cli_events; parse_codex_line = cli_spec.parse_codex_line

        line = json.dumps({
            "type": "response.incomplete",
            "response": {
                "incomplete_details": {"reason": "max_output_tokens"},
                "usage": {
                    "input_tokens": 120,
                    "output_tokens": 256,
                    "total_tokens": 376,
                    "output_tokens_details": {"reasoning_tokens": 256},
                    "raw_secret": "should-not-leak",
                },
            },
        })
        events = parse_codex_line(line)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["failure_kind"], "token_limit")
        self.assertEqual(events[0]["incomplete_reason"], "max_output_tokens")
        self.assertEqual(
            events[0]["usage"],
            {"input_tokens": 120, "output_tokens": 256, "total_tokens": 376, "reasoning_tokens": 256},
        )
        outcome = normalize_cli_events("codex", events, model_requested="cloudflare/gpt-oss-20b", returncode=0)
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["failure_kind"], "token_limit")
        self.assertEqual(outcome["incomplete_reason"], "max_output_tokens")
        self.assertEqual(outcome["usage"]["reasoning_tokens"], 256)
        self.assertNotIn("raw_secret", outcome["usage"])


if __name__ == "__main__":
    unittest.main()
