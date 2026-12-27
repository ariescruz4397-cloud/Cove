"""Pure stdlib tests for explicitly authorized host diagnostics (no real host calls)."""
import os
from pathlib import Path
import asyncio
import tempfile
from unittest.mock import AsyncMock, Mock
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "open_webui" / "cove"))
import host_diagnostics as diag
import cli_runner


class HostDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def test_explicit_trigger(self):
        self.assertTrue(diag.requested("/macnas inspect resources"))
        self.assertTrue(diag.requested("/macnas\ninspect resources"))
        for text in ("", "/macnas2", "Use /macnas", "/MACNAS", "x\n/macnas"):
            self.assertFalse(diag.requested(text))

    async def test_disabled_and_root_refused(self):
        for flag,uid in ((False,960),(True,0)):
            with patch.object(diag,'enabled',return_value=flag), patch.object(diag.os,'geteuid',return_value=uid,create=True), \
                 patch.object(asyncio,'create_subprocess_exec') as start:
                self.assertEqual((await diag.collect())['status'],'unavailable')
                start.assert_not_called()

    async def test_commands_and_clean_env(self):
        proc=Mock(returncode=0, wait=AsyncMock(return_value=0))
        proc.stdout.read=AsyncMock(return_value=b'')
        with patch.object(diag,'permitted',return_value=True), patch.object(asyncio,'create_subprocess_exec',return_value=proc) as start:
            result=await diag.collect()
            self.assertEqual(result['status'],'unavailable')
            self.assertEqual([c.args for c in start.call_args_list],
                             [argv for group in diag.COMMANDS.values() for argv in group])
            for call in start.call_args_list:
                self.assertTrue(call.args[0].startswith('/usr/bin/'))
                self.assertEqual(call.kwargs['env'],diag.SAFE_ENV)
                self.assertEqual(call.kwargs['stdin'],asyncio.subprocess.DEVNULL)
                self.assertEqual(call.kwargs['stderr'],asyncio.subprocess.DEVNULL)
            self.assertEqual([cmd[-1] for cmd in diag.COMMANDS['cove-health']],
                             ['http://127.0.0.1:4274/health','http://127.0.0.1:4275/health'])

    def test_per_path_and_unavailable_states(self):
        health=diag.COMMANDS['cove-health'][0]
        self.assertEqual(diag._reading(health,b'200',0)['status'],'reported')
        for body in (b'503',b'000',b'401',b'302',b''):
            self.assertEqual(diag._reading(health,body,0)['status'],'unavailable')
        self.assertEqual(diag._reading(health,b'200',1)['status'],'unavailable')
        for cmd in diag.COMMANDS['disk']:
            row=diag._reading(cmd,b'Size Used Avail Use% Mounted on\n100 41 50 46% /',0)
            self.assertEqual((row['path'],row['mount'],row['available_bytes']),(cmd[-1],'/',50))
        self.assertEqual(diag._reading(cmd,b'100 41 50 46% /private',0)['status'],'unavailable')
        sensor=diag.COMMANDS['temperature'][0]
        for body in (b'{}',b'not JSON',b'{"x":{"y":{"temp1_max":95}}}',b'[]'):
            self.assertEqual(diag._reading(sensor,body,0)['status'],'unavailable')
        row=diag._reading(sensor,b'{"chip":{"x":{"temp1_input":37.5,"temp2_input":false}}}',0)
        self.assertEqual(row['celsius'],[37.5])
        self.assertNotIn("chip",str(row))

    async def test_pipe_budget_deadline_and_cancellation(self):
        for how in ('over','timeout','cancel','stop'):
            proc=Mock(returncode=None,communicate=AsyncMock())
            entered=asyncio.Event()
            async def read(n):
                entered.set()
                if how=='over':
                    return b'x'*n
                await asyncio.Event().wait()
            proc.stdout.read=read
            loop=asyncio.get_running_loop()
            with patch.object(asyncio,'create_subprocess_exec',return_value=proc):
                task=asyncio.create_task(diag._capture(diag.COMMANDS['system'][0],
                    loop.time()+(.03 if how=='timeout' else 3),lambda: how=='stop' and entered.is_set()))
                await asyncio.wait_for(entered.wait(),1)
                if how=='cancel':
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    result=await asyncio.wait_for(task,1)
                    self.assertEqual((result['output'],result['truncated']),('',how=='over'))
                proc.kill.assert_called_once()
                proc.communicate.assert_awaited_once()

    def test_exclusive_files_and_invalid_helper_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest=Path(tmp)
            binds=diag.prepare_bindings(dest,{'commands':{}})
            self.assertEqual(len(binds),2)
            for file,_ in binds:
                self.assertEqual(Path(file).stat().st_mode & 0o777,0o400)
            with self.assertRaises(FileExistsError):
                diag.prepare_bindings(dest,{})
            with patch.object(sys,'argv',['helper','not-a-command','arg']), patch.object(Path,'read_text',return_value='{"commands":{}}'):
                with self.assertRaises(SystemExit) as err:
                    exec(diag.HELPER_SOURCE,{})
            self.assertEqual(err.exception.code,2)

class RoundTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from contextlib import ExitStack
        stack=ExitStack()
        self.addCleanup(stack.close)
        self.root=Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.runner=cli_runner.OfficialCliEngineRunner(provision_root=self.root)
        self.kw=dict(engine='codex',route_model='cove:model:fixture/a',prompt='fixture',
                     workspace_dir=self.root/'ws',run_root=self.root/'run',
                     upstream_base_url='http://127.0.0.1:1',gateway_token='fixture',
                     host_diagnostics=True,validate_route_fn=lambda *_:dict(ok=True))
        self.kw['workspace_dir'].mkdir()
        self.runner.provisioning_status=Mock(return_value=dict(available=True))
        self.runner._resolve_manifest=Mock(return_value=({'cliDir':'fixture'},None,None))
        self.runner._build_round_spec=Mock()
        self.collect=stack.enter_context(patch.object(cli_runner,'collect',new_callable=AsyncMock))
        self.collect.return_value={'commands':{}}
        self.bwrap=stack.enter_context(patch.object(cli_runner,'build_bwrap_argv',return_value=['fixture']))
        self.broker=stack.enter_context(patch.object(cli_runner,'ScopedGatewayBroker')).return_value
        self.start=stack.enter_context(patch.object(asyncio,'create_subprocess_exec'))
        self.outcome=stack.enter_context(patch.object(cli_runner,'normalize_cli_events'))
        self.proc=Mock(stdin=None,returncode=0,wait=AsyncMock(return_value=0))
        self.proc.stdout.readline=AsyncMock(return_value=b'')
        self.proc.stderr.read=AsyncMock(return_value=b'')
        self.start.return_value=self.proc

    def assert_clean(self):
        self.assertFalse(list(self.root.rglob('metrics-*')))
        self.assertFalse(list(self.root.rglob('macnas-diagnostics.*')))

    async def test_no_capture_for_normal_or_fixture(self):
        self.start.side_effect=OSError('synthetic')
        await self.runner.run_engine_job(**{**self.kw,'host_diagnostics':False})
        self.runner.provisioning_status.return_value.update(fixture=True)
        await self.runner.run_engine_job(**self.kw)
        self.collect.assert_not_awaited()
        self.assertEqual(self.bwrap.call_args.kwargs['extra_ro_binds'],[])
        self.assert_clean()

    async def test_stop_before_worker_and_launch_failure(self):
        self.collect.side_effect=lambda _: {'commands':{}}
        await self.runner.run_engine_job(**self.kw,is_stop_requested=lambda: self.collect.await_count>0)
        self.start.assert_not_awaited()
        self.start.side_effect=OSError('fixture')
        result=await self.runner.run_engine_job(**self.kw)
        self.assertFalse(result['ok'])
        self.assertEqual(len(self.bwrap.call_args.kwargs['extra_ro_binds']),2)
        self.assert_clean()

    async def test_cancel_active_worker(self):
        entered=asyncio.Event()
        async def block():
            entered.set()
            await asyncio.Event().wait()
        self.proc.stdout.readline=block
        self.proc.returncode=None
        task=asyncio.create_task(self.runner.run_engine_job(**self.kw))
        await asyncio.wait_for(entered.wait(),2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.proc.kill.assert_called_once()
        self.broker.stop.assert_called_once()
        self.assert_clean()

    async def test_fresh_snapshot_and_complete_checkpoint_per_round(self):
        self.broker.summary.side_effect=[dict(upstreamStatuses=[429],servedModels=[]),
                                         dict(upstreamStatuses=[200],servedModels=['fixture/b'])]
        self.outcome.side_effect=[dict(ok=False,failure_kind='quota'),dict(ok=True,text='complete')]
        def snapshot(_):
            self.assert_clean()
            return {'commands':{}}
        self.collect.side_effect=snapshot
        cp=Mock(return_value='checked')
        result=await self.runner.run_engine_job(**self.kw,free_handoff_models=['cove:model:fixture/b'],
                                                save_checkpoint_cb=cp)
        self.assertTrue(result['ok'])
        self.assertEqual(self.collect.await_count,2)
        cp.assert_called_once()
        self.assert_clean()

    async def test_skipped_files_prevent_handoff(self):
        self.broker.summary.return_value=dict(upstreamStatuses=[429],servedModels=[])
        self.outcome.return_value=dict(ok=False,failure_kind='quota')
        with patch.object(cli_runner,'collect_workspace_files',return_value={'skipped':1}):
            result=await self.runner.run_engine_job(**self.kw,free_handoff_models=['cove:model:fixture/b'],
                                                    save_checkpoint_cb=lambda *_:'unused')
        self.assertEqual(result['error']['code'],'HANDOFF_CHECKPOINT_FAILED')
        self.assertEqual(self.collect.await_count,1)
        self.assert_clean()


if __name__ == "__main__":
    unittest.main()
