"""Optional Linux acceptance test using a provisioned Codex and in-memory Responses."""
import asyncio
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "open_webui" / "cove"))
import cli_runner
import gateway_broker


class OfflineResponses:
    """No TCP listener or provider. Only the actual private job socket is used."""
    status = 200
    seen = []
    checked = False

    def __init__(self, *args, **kwargs):
        pass

    def request(self, method, path, body, headers):
        assert method == "POST" and path.endswith("/responses")
        payload = json.loads(body)
        tools = [t.get('name') for t in payload.get('tools', [])]
        inputs = payload.get('input', [])
        output = [item.get('output', '') for item in inputs if item.get('type') == 'function_call_output']
        self.seen.append((len(output), 'exec_command' in tools))
        if output:
            type(self).checked = 'CHECKED-READ-ONLY' in str(output[-1])
        events = []
        def emit(name, **data):
            events.append("event: " + name + "\ndata: " + json.dumps(dict(type=name,**data)) + "\n\n")
        emit("response.created",response={"id":"resp_qa","status":"in_progress","output":[]})
        if len(self.seen) == 1:
            code = """import json, os, subprocess, sys
from pathlib import Path
for suffix in ['py','json']:
    path = Path('/run/cove-macnas.' + suffix)
    assert path.is_file()
    assert os.statvfs(path).f_flag & os.ST_RDONLY
    try:
        path.open('ab').close()
    except OSError:
        pass
    else:
        raise AssertionError('writable')
result = subprocess.check_output(['/usr/bin/python3','/run/cove-macnas.py','system'])
assert json.loads(result)['results'][0]['output'] == 'SYNTHETIC-SYSTEM'
assert not Path('/workspace/macnas-diagnostics.json').exists()
assert 'COVE_ENABLE_HOST_DIAGNOSTICS' not in os.environ
assert 'QA_PRIVATE_MARKER' not in os.environ
status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
assert int(status['NoNewPrivs']) == 1
assert all(int(status[k], 16) == 0 for k in ('CapEff','CapPrm','CapInh','CapAmb'))
assert all(line.split(':')[0].strip() == 'lo' for line in Path('/proc/net/dev').read_text().splitlines()[2:])
assert set(os.listdir('/sys/class/net')) <= {'lo'} if Path('/sys/class/net').exists() else True
Path('result.txt').write_text('CHECKED-READ-ONLY')
print('CHECKED-READ-ONLY')"""
            cmd = "/usr/bin/python3 - <<'PY'\n" + code + "\nPY"
            item=dict(type="function_call", name="exec_command", arguments=json.dumps({"cmd":cmd}),
                      id="fc_1", call_id="call_qa",status="completed")
        else:
            item=dict(type="message",role="assistant",id="msg_qa",status="completed",
                      content=[dict(type="output_text",text="Done",annotations=[])])
        emit("response.output_item.added", output_index=0,item=item)
        emit("response.output_item.done", output_index=0,item=item)
        emit("response.completed",response={"id":"resp_qa","status":"completed","output":[item]})
        self.stream=io.BytesIO(''.join(events).encode())

    def getresponse(self):
        return self

    def getheaders(self):
        return [('Content-Type','text/event-stream')]

    def read1(self, n):
        return self.stream.read(n)

    def close(self):
        pass


@unittest.skipUnless(os.environ.get("COVE_QA_CODEX_ROOT"), "requires provisioned isolated CLI")
class CodexOffline(unittest.IsolatedAsyncioTestCase):
    async def test_nested_reader(self):
        runner=cli_runner.OfficialCliEngineRunner(provision_root=os.environ["COVE_QA_CODEX_ROOT"])
        async def fake_capture(*args):
            return {"status":"reported","commands":{"system":[{"output":"SYNTHETIC-SYSTEM"}]}}
        OfflineResponses.seen=[]
        OfflineResponses.checked=False
        with tempfile.TemporaryDirectory(dir="/tmp") as root, \
                patch.object(cli_runner,"collect",fake_capture), \
                patch.object(gateway_broker.http.client,"HTTPConnection",OfflineResponses), \
                patch.dict(os.environ,QA_PRIVATE_MARKER="not-for-children"):
            workspace=Path(root)/"workspace"
            workspace.mkdir()
            result=await runner.run_engine_job(engine="codex",route_model="cove:model:groq/qa",
                prompt="Check the supplied synthetic fixture.",workspace_dir=workspace,
                run_root=Path(root)/"run",upstream_base_url="http://127.0.0.1:1",
                gateway_token="synthetic",validate_route_fn=lambda *_:{"ok":True},
                timeout_seconds=45,host_diagnostics=True)
            self.assertTrue(result.get('ok'),(result.get('error',{}),OfflineResponses.seen))
            self.assertEqual(OfflineResponses.seen,[(0,True),(1,True)])
            self.assertTrue(OfflineResponses.checked)
            self.assertEqual([f.name for f in workspace.iterdir()],['result.txt'])
            self.assertEqual((workspace/"result.txt").read_bytes(),b'CHECKED-READ-ONLY')
            self.assertFalse(list(Path(root).rglob('macnas-diagnostics.*')))
