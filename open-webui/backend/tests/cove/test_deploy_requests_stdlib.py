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
from _deployment_test_pkg.deploy_requests import validate_plan, reviewed_snapshot, review, approve, cancel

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
        with self.assertRaises(ValueError): approve(self.store,"owner",self.pid,"wrong")
        a=approve(self.store,"owner",self.pid,r["digest"])
        self.assertEqual(a["status"],"approved-awaiting-deployer")
        self.assertEqual(a["approvedBy"],"owner")
        with self.assertRaises(ValueError): approve(self.store,"owner",self.pid,r["digest"])
        self.assertEqual(cancel(self.store,"owner",self.pid,r["digest"])["status"],"cancelled")

    def test_new_checkpoint_invalidates_approval(self):
        r=review(self.store,"owner",self.pid)
        (self.workspace/"app.py").write_text("changed")
        self.store.save_checkpoint("owner",self.pid)
        self.assertEqual(self.store.get_project("owner",self.pid)["deploymentReview"]["status"],"stale")
        with self.assertRaises(ValueError): approve(self.store,"owner",self.pid,r["digest"])
        self.assertNotEqual(review(self.store,"owner",self.pid)["digest"],r["digest"])

    def test_checkpoint_tampering_refused(self):
        r=review(self.store,"owner",self.pid)
        cp=self.store.snapshot_base_dir("owner",self.pid,self.rev)
        (cp/"app.py").write_text("corrupt")
        with self.assertRaises(ValueError): approve(self.store,"owner",self.pid,r["digest"])

    def test_owner_and_busy_guards(self):
        with self.assertRaises(FileNotFoundError): review(self.store,"other",self.pid)
        self.store.update_project("owner",self.pid,{"busy":True})
        with self.assertRaises(ValueError): reviewed_snapshot(self.store,"owner",self.pid)

    def test_extra_snapshot_file_refused(self):
        cp=self.store.snapshot_base_dir("owner",self.pid,self.rev)
        (cp/"unexpected.txt").write_text("not in manifest")
        with self.assertRaises(ValueError): reviewed_snapshot(self.store,"owner",self.pid)


if __name__=="__main__":
    unittest.main()
