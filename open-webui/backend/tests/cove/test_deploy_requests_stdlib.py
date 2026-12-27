"""Offline approval workflow; no host commands or deployment."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

import types
pkg = types.ModuleType("_deployment_test_pkg")
pkg.__path__ = [str(Path(__file__).resolve().parents[2] / "open_webui" / "cove")]
sys.modules[pkg.__name__] = pkg
from _deployment_test_pkg.store import CoveWorkspaceStore
from _deployment_test_pkg.deploy_requests import validate_plan, reviewed_snapshot, review, approve, cancel, verified_handoff

PLAN = {"version":1,"runtime":"python-fastapi","summary":"Private dashboard",
        "build":["python -m build"],"start":"uvicorn backend.main:app",
        "healthPath":"/health","access":"private-lan","authentication":"required",
        "hostDiagnostics":True,"testEvidence":"Offline tests passed; needs independent validation."}


class DeploymentApprovalTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.store=CoveWorkspaceStore(Path(t.name))
        p=self.store.create_project("owner",title="Pulse",mode="code",engine="codex",profile="fixture")
        self.pid=p["id"]
        self.workspace=self.store.workspace_dir("owner",self.pid)
        (self.workspace/"cove-deploy.json").write_text(json.dumps(PLAN))
        (self.workspace/"app.py").write_text("not executed")
        self.rev=self.store.save_checkpoint("owner",self.pid)["summary"]["rev"]

    def test_plan_constraints(self):
        for change in ({"access":"public"},{"authentication":"none"},{"healthPath":"https://example.test"},
                       {"healthPath":"/../secret"},{"runtime":["python"]},{"hostDiagnostics":"yes"},{"extra":"x"}):
            with self.assertRaises(ValueError):
                validate_plan(json.dumps({**PLAN,**change}).encode())
        self.assertEqual(validate_plan(json.dumps(PLAN).encode())["access"],"private-lan")

    def test_review_approve_cancel(self):
        r=review(self.store,"owner",self.pid)
        self.assertEqual(r["status"],"pending-review")
        self.assertEqual(r["revision"],self.rev)
        with self.assertRaises(ValueError): approve(self.store,"owner",self.pid,"wrong",r["requestId"])
        a=approve(self.store,"owner",self.pid,r["digest"],r["requestId"])
        self.assertEqual(a["status"],"approved-awaiting-deployer")
        self.assertEqual(a["approvedBy"],"owner")
        with self.assertRaises(ValueError): approve(self.store,"owner",self.pid,r["digest"],r["requestId"])
        self.assertEqual(cancel(self.store,"owner",self.pid,r["digest"],r["requestId"])["status"],"cancelled")

    def test_new_checkpoint_invalidates_approval(self):
        r=review(self.store,"owner",self.pid)
        (self.workspace/"app.py").write_text("changed")
        self.store.save_checkpoint("owner",self.pid)
        self.assertEqual(self.store.get_project("owner",self.pid)["deploymentReview"]["status"],"stale")
        with self.assertRaises(ValueError): approve(self.store,"owner",self.pid,r["digest"],r["requestId"])
        self.assertNotEqual(review(self.store,"owner",self.pid)["digest"],r["digest"])

    def test_checkpoint_tampering_refused(self):
        r=review(self.store,"owner",self.pid)
        cp=self.store.snapshot_base_dir("owner",self.pid,self.rev)
        (cp/"app.py").write_text("corrupt")
        with self.assertRaises(ValueError): approve(self.store,"owner",self.pid,r["digest"],r["requestId"])

    def test_owner_and_busy_guards(self):
        with self.assertRaises(FileNotFoundError): review(self.store,"other",self.pid)
        self.store.update_project("owner",self.pid,{"busy":True})
        with self.assertRaises(ValueError): reviewed_snapshot(self.store,"owner",self.pid)

    def test_extra_snapshot_file_refused(self):
        cp=self.store.snapshot_base_dir("owner",self.pid,self.rev)
        (cp/"unexpected.txt").write_text("not in manifest")
        with self.assertRaises(ValueError): reviewed_snapshot(self.store,"owner",self.pid)


    def test_replay_revocation_and_operator_verification(self):
        owner = types.SimpleNamespace(id='owner', role='admin')
        def decision(fn, r):
            return fn(self.store, 'owner', self.pid, r['digest'], r['requestId'])
        def verify(r):
            return verified_handoff(self.store, owner, self.pid, r['digest'], r['requestId'])
        r = review(self.store, 'owner', self.pid)
        self.assertEqual(r, review(self.store, 'owner', self.pid))
        with self.assertRaises(ValueError):
            verify(r)
        decision(cancel, r)
        new = review(self.store, 'owner', self.pid)
        self.assertEqual(r['digest'], new['digest'])
        self.assertNotEqual(r['requestId'], new['requestId'])
        for fn in (approve, cancel):
            with self.assertRaises(ValueError):
                decision(fn, r)
        decision(approve, new)
        self.assertEqual(verify(new)['files'], new['files'])
        owner.role = 'user'
        with self.assertRaises(PermissionError):
            verify(new)
        owner.role = 'admin'
        cp = self.store.snapshot_base_dir('owner', self.pid, self.rev)
        (cp/'app.py').write_bytes(b'x' * (cp/'app.py').stat().st_size)
        with self.assertRaises(ValueError):
            verify(new)
        decision(cancel, new)
        with self.assertRaises(ValueError):
            verify(new)

    def test_strict_encoding_and_ambiguous_fields(self):
        raw = json.dumps(PLAN).encode()
        for data in (b'{"version":1,'+raw[1:], b'\xff', b'['*1600+b']'*1600, b' '*16385,
                     *(json.dumps({**PLAN, **bad}).encode() for bad in (
                        {'summary':'a\u202eb'}, {'summary':'a\ud800'}, {'version':True},
                        {'start':'line1\nline2'}, {'healthPath':'//example.org'},
                        {'build':['demo']*13}, {'testEvidence':'x'*2001}))):
            with self.subTest(length=len(data)), self.assertRaises(ValueError):
                validate_plan(data)

    def test_manifest_limits_and_links(self):
        cp = self.store.snapshot_base_dir('owner', self.pid, self.rev)
        file = cp.parent/'manifest.json'
        original = file.read_bytes()
        def reject():
            with self.assertRaises(ValueError):
                reviewed_snapshot(self.store, 'owner', self.pid)
        for field, value in [('size',True), ('size',33554433), ('sha256','f'*63),
                             ('name','../file'), ('name','.env'), ('name','a//b'), ('name','x\\y')]:
            manifest = json.loads(original)
            manifest['files'][0][field] = value
            file.write_text(json.dumps(manifest))
            reject()
        for count in (2, 5001):
            manifest = json.loads(original)
            manifest['files'] = [manifest['files'][0]] * count
            file.write_text(json.dumps(manifest))
            reject()
        manifest = json.loads(original)
        manifest['rev'] = 'other'
        file.write_text(json.dumps(manifest))
        reject()
        file.write_bytes(original)
        (cp/'extra-dir').mkdir()
        reject()
        (cp/'extra-dir').rmdir()
        if sys.platform.startswith('linux'):
            (cp/'linked').symlink_to(cp/'app.py')
            reject()
            (cp/'linked').unlink()
            (cp.parent/'hardlink').hardlink_to(cp/'app.py')
            reject()

    def test_changed_workspace_without_new_revision(self):
        r = review(self.store, 'owner', self.pid)
        (self.workspace/'app.py').write_bytes(b'x' * (self.workspace/'app.py').stat().st_size)
        with self.assertRaises(ValueError):
            approve(self.store, 'owner', self.pid, r['digest'], r['requestId'])

    def test_no_stale_commit_after_concurrent_cancel(self):
        from unittest.mock import patch
        import _deployment_test_pkg.deploy_requests as d
        r = review(self.store, 'owner', self.pid)
        def intervening_cancel(*args):
            snap = reviewed_snapshot(*args)
            cancel(*args, r['digest'], r['requestId'])
            return snap
        with patch.object(d, 'reviewed_snapshot', intervening_cancel), self.assertRaises(ValueError):
            approve(self.store,'owner',self.pid,r['digest'],r['requestId'])
        self.assertEqual(self.store.get_project('owner', self.pid)['deploymentReview']['status'], 'cancelled')

    def test_build_invalidates_approval_even_without_another_checkpoint(self):
        r = review(self.store, 'owner', self.pid)
        approve(self.store,'owner',self.pid,r['digest'],r['requestId'])
        for state in [True, False]:
            self.store.update_project('owner', self.pid, {'busy':state})
            self.assertEqual(self.store.get_project('owner', self.pid)['deploymentReview']['status'], 'stale')

if __name__=="__main__":
    unittest.main()
