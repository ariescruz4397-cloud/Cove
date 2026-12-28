"""Real private runtime and broker, synthetic Messages server in a second private netns."""
import asyncio
from itertools import count
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if __name__ == "__main__" and sys.argv[1:] == ["private"]:
    sys.path.insert(0, "/test-src")
import test_cli_sandbox_stdlib as harness


@unittest.skipUnless(sys.platform.startswith("linux"), "needs Linux bwrap")
class TestClone(unittest.TestCase):
    def test_other_engine_contracts(self):
        spec = harness.cli_spec
        with tempfile.TemporaryDirectory() as d:
            runner = harness.OfficialCliEngineRunner(provision_root=d)
            for engine, version in [('codex','0.180.0'),('opencode','2.3.2'),('antigravity','1.6.4')]:
                self.assertEqual(spec.PINNED_VERSIONS[engine], version)
                binary = '/opt/cove-cli/' + engine
                argv, env = runner._build_round_spec(
                    engine=engine, manifest_spec={'cliDir':d,'binaryInSandbox':binary},
                    route_model='cove:model:gemini/gemini-4-hydrogen', prompt='fixture prompt',
                    max_turns=1, timeout_seconds=5, spec_path=Path(d)/engine)
                self.assertEqual(argv[0], binary)
                self.assertNotIn('COVE_RELAY',env)
                self.assertNotIn('runtime.cjs',str(argv))
        self.assertEqual(spec.parse_opencode_line('{"type":"text","part":{"text":"ok"}}')[0]['text'],'ok')
        self.assertEqual(spec.parse_antigravity_line('{"event":"init"}')[0]['source'],'antigravity-cli')
        self.assertEqual(spec.parse_codex_line('{"type":"turn.completed"}')[0]['type'],'turn_complete')

    def test_private_runtime(self):
        p = harness._run_outer_child(Path(__file__).resolve(), "private")
        self.assertEqual(p.returncode, 0, (p.stderr + p.stdout)[-2100:])
        self.assertIn("passed cc-clone", p.stdout)


tool_ids = count()


def stream(*blocks, truncated=False):
    events = [dict(type="message_start", message={"usage": {"input_tokens": 42}})]
    tool = False
    for i, block in enumerate(blocks):
        if isinstance(block, tuple):
            tool = True
            name, args = block
            start = dict(type="tool_use", id=f"call-{next(tool_ids)}", name=name, input={})
            delta = dict(type="input_json_delta", partial_json=json.dumps(args))
        elif isinstance(block, str):
            start = dict(type="text", text="")
            delta = dict(type="text_delta", text=block)
        else:
            start, delta = block, None
        events.append(dict(type="content_block_start", index=i, content_block=start))
        if delta:
            events.append(dict(type="content_block_delta", index=i, delta=delta))
        events.append(dict(type="content_block_stop", index=i))
    if not truncated:
        events.extend([dict(type="message_delta", delta=dict(stop_reason="tool_use" if tool else "end_turn"),
                            usage={"output_tokens": 12}), dict(type="message_stop")])
    return "".join("data: "+json.dumps(e)+"\r\n\r\n" for e in events).encode()


requests, responses, checkpoints = [], [], []
first, other = "cove:model:fixture/first", "cove:model:fixture/other"
token = "TEST_ONLY_SYNTHETIC_BROKER_1234567890"


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        assert self.headers.get("Authorization") == "Bearer "+token
        assert self.headers.get("X-Cove-Engine") == "claude"
        assert self.path.endswith("/messages")
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        assert token.encode() not in raw and b"HOST_SECRET_SHOULD" not in raw
        req = json.loads(raw)
        assert req["model"] in (first, other)
        assert len(req["tools"]) == 6 and req["max_tokens"] == 4096
        requests.append(req)
        response = responses.pop(0)
        if response == "hold":
            released.wait(8)
            return
        status = response if isinstance(response, int) else 200
        payload = b"{}" if status != 200 else response
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        if status == 200:
            self.send_header("X-Cove-Served-Model", "fixture/wrong" if b"wrong-source" in payload else req["model"].removeprefix("cove:model:"))
        self.end_headers()
        self.wfile.write(payload)


released = threading.Event()


async def exercise():
    harness._bring_lo_up()
    harness._drop_all_caps_and_nnp()
    root = Path("/tmp/qa")
    root.mkdir()
    clone = root / "cc-clone"
    clone.mkdir()
    runtime = clone / "runtime.cjs"
    shutil.copyfile("/cove-src/cc_clone/runtime.cjs", runtime)
    runner = harness.OfficialCliEngineRunner(provision_root=root, allow_test_double=False)
    st = runner.provisioning_status("claude", verify_runtime=True)
    assert st["available"] and st["executionMode"] == "cc-clone" and not st["fixture"], st
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    ws = root / "workspace"
    ws.mkdir()
    events, procs = [], []
    stopped = False

    def checkpoint(label, meta):
        checkpoints.append((meta, (ws/"sample.txt").read_bytes()))
        return "fixture-rev"

    async def run(*scripts, model=first, **kwargs):
        assert not responses
        responses.extend(scripts)
        res = await runner.run_engine_job(
            engine="claude", route_model=model, prompt="Exercise workspace tools",
            workspace_dir=ws, run_root=tempfile.mkdtemp(dir=root),
            upstream_base_url=f"http://127.0.0.1:{srv.server_port}", gateway_token=token,
            validate_route_fn=lambda eng, m: {"ok": eng == "claude" and m in (first, other),
                                               "engine":eng, "routeKind":"model","model":m},
            save_checkpoint_cb=checkpoint, publish_cb=events.append,
            register_proc=procs.append, is_stop_requested=lambda: stopped, timeout_seconds=30, **kwargs)
        assert not responses, (res, len(responses), len(requests))
        return res

    redacted = {"type":"redacted_thinking","data":"opaque-fixture-only"}
    file = {"file_path":"sample.txt"}
    read = ("Read", file)
    write = ("Write", {**file,"content":"alpha\n"})
    edit = ("Edit", {**file,"old_string":"alpha","new_string":"beta"})
    result = await run(stream(redacted,write),stream(read,edit),
                       stream(("Glob",{"pattern":"*.txt"}),("Grep",{"pattern":"beta"}),
                              ("Bash",{"command":"wc sample.txt"})),stream("Verified"))
    assert result["ok"], requests[-1]["messages"][-1]
    final = result["final"]
    assert final["executionMode"] == "cc-clone" and final["cli_version"] == st["pinnedVersion"]
    assert final["served_model"] == "fixture/first" and final["text"] == "Verified", final
    assert "opaque-fixture-only" not in json.dumps([events, result])
    assert requests[1]["messages"][1]["content"][0] == redacted
    assert "alpha" in requests[2]["messages"][-1]["content"][0]["content"]
    output = requests[-1]["messages"][-1]["content"]
    assert "sample.txt" in output[0]["content"] and "beta" in output[1]["content"] and "exit code: 0" in output[2]["content"], output
    assert (ws/"sample.txt").read_bytes() == b"beta\n"
    result = await run(stream(read),stream("Continued"))
    assert result["ok"] and "beta" in str(requests[-1]["messages"][-1]), result
    assert "opaque-fixture-only" not in str(requests[-1])
    result = await run(stream(("Write",{**file,"content":"saved"})),429,stream(read),stream("Resumed"),
                       free_handoff_models=["cove:model:fixture/paid",other])
    assert result["ok"] and checkpoints[0][1]==b"saved" and requests[-1]["model"]==other, result
    assert "saved" in str(requests[-1]["messages"][-1]) and len(result["handoffs"])==1
    assert not (await run(model="cove:subscription:openai/test"))["ok"]
    assert not (await run(model="cove:model:fixture/paid"))["ok"]
    r = await run(stream(("Write", {**file, "content":"wrong-source"})))
    assert not r["ok"] and r["error"]["code"]=="CC_CLONE_MODEL_UNCONFIRMED" and (ws/"sample.txt").read_bytes()==b"saved", r
    (ws/".env").write_text("FIXTURE_PRIVATE")
    (ws/"link").symlink_to(ws/".env")
    invalid = [("Read",{"file_path":p}) for p in ["../etc/passwd","/proc/self/environ",".env","link","/tmp/home",".workbuddy/config"]]
    invalid += [("Bash",{"command":c}) for c in ["cat /etc/passwd","curl http://127.0.0.1","echo ok; env","ln -s .env x","pwd && ls"]]
    invalid += [("Write",{"file_path":"../escaped","content":"x"})]
    r = await run(stream(*invalid),stream("False success"))
    assert not r["ok"] and not (root/"escaped").exists(), r
    assert all(b.get("is_error") for b in requests[-1]["messages"][-1]["content"])
    assert "FIXTURE_PRIVATE" not in str(requests)
    too_many = stream(*([read]*33))
    for bad in [too_many,stream("text").replace(b"end_turn",b"max_tokens"),stream("Partial",truncated=True),stream(("MCP",{})),stream(),b"data: {broken}\n\n",503]:
        r = await run(bad)
        assert not r["ok"] and r["error"]["message"],r
    assert not (await run(stream(read),max_turns=1))["ok"]
    task=asyncio.create_task(run("hold"))
    for _ in range(120):
        await asyncio.sleep(.05)
        if procs[-1] and not responses:
            break
    proc = procs[-1]
    assert proc is not None and not responses
    stopped=True
    proc.kill()
    released.set()
    r = await task
    assert r["stopped"] and proc.returncode is not None and procs[-1] is None
    assert (ws/"sample.txt").read_bytes()==b"saved"
    extra = clone/"unapproved"
    extra.write_bytes(b"no")
    assert not runner.provisioning_status("claude",verify_runtime=True)["available"]
    extra.unlink()
    runtime.write_bytes(b"tampered")
    assert not runner.provisioning_status("claude",verify_runtime=True)["available"]
    srv.shutdown()
    srv.server_close()
    print("passed cc-clone", len(requests))


if __name__ == "__main__" and sys.argv[1:] == ["private"]:
    asyncio.run(exercise())
