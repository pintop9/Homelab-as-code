"""hermes-status.py: what it reports from kubectl's JSON (kubectl is mocked).
Run: python -m unittest discover -s hermes/status/tests"""
import importlib.util
import os
import unittest
from unittest.mock import patch

_p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hermes-status.py")
_spec = importlib.util.spec_from_file_location("hermes_status", _p)
hs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hs)

READY = {"type": "Ready", "status": "True"}


def pod(name, ready=True, waiting=None, phase="Running"):
    cs = {"ready": ready, "restartCount": 3, "state": {"waiting": {"reason": waiting}} if waiting else {"running": {}}}
    return {"metadata": {"name": name}, "status": {"phase": phase, "containerStatuses": [cs],
                                                   "conditions": [READY] if ready else []}}


def fake(*args, **_):
    kind = args[1]
    if kind == "nodes":
        return {"items": [{"metadata": {"name": "minikube"}, "status": {"conditions": [READY]}}]}
    if kind == "agents.api.kagent.dev":
        return {"items": [{"metadata": {"name": "hermes"}, "status": {"conditions": [READY]}},
                          {"metadata": {"name": "coder"}, "status": {"conditions": [
                              {"type": "Ready", "status": "False", "reason": "SnapshotBuilding"}]}}]}
    if kind == "pods":
        ns = args[3]
        if ns == "kagent":
            return {"items": [pod("controller"), pod("hermes-0", False, "CrashLoopBackOff"),
                              pod("job-1", False, phase="Succeeded")]}
        return {"items": [pod(f"{ns}-a")]}
    if kind == "applications.argoproj.io":
        return {"status": {"sync": {"status": "Synced", "revision": "abcdef123456"},
                           "health": {"status": "Healthy"}, "operationState": {"phase": "Succeeded"}}}
    raise AssertionError(args)


class CollectTests(unittest.TestCase):
    def test_collect(self):
        with patch.object(hs, "_kubectl", side_effect=fake):
            out = hs.collect()
        self.assertTrue(out["cluster"]["ok"])
        self.assertEqual(out["nodes"], [{"name": "minikube", "ready": True}])
        self.assertEqual([(a["name"], a["ready"], a["reason"]) for a in out["agents"]],
                         [("hermes", True, ""), ("coder", False, "SnapshotBuilding")])
        self.assertEqual(out["pods"]["kagent"], {"ready": 1, "total": 2,
                                                 "bad": ["hermes-0: CrashLoopBackOff (restarts 3)"]})
        self.assertEqual(out["pods"]["argocd"]["ready"], 1)
        self.assertEqual(out["argocd"]["revision"], "abcdef1")
        self.assertEqual(out["argocd"]["health"], "Healthy")

    def test_older_kagent_group_still_read(self):
        def old(*args, **kw):
            if args[1] == "agents.api.kagent.dev":
                raise RuntimeError("no agents in that group")
            return fake(*(("get", "agents.api.kagent.dev") + args[2:] if args[1] == "agents.kagent.dev" else args), **kw)
        with patch.object(hs, "_kubectl", side_effect=old):
            out = hs.collect()
        self.assertNotIn("agents_error", out)
        self.assertEqual(out["agents"][0]["name"], "hermes")

    def test_agents_unreadable_keeps_first_error(self):
        def none(*args, **kw):
            if args[1].startswith("agents."):
                raise RuntimeError(f"no {args[1]}")
            return fake(*args, **kw)
        with patch.object(hs, "_kubectl", side_effect=none):
            out = hs.collect()
        self.assertEqual(out["agents_error"], "no agents.api.kagent.dev")

    def test_cluster_down(self):
        with patch.object(hs, "_kubectl", side_effect=RuntimeError("connection refused")):
            out = hs.collect()
        self.assertEqual(out["cluster"], {"ok": False, "error": "connection refused"})
        self.assertNotIn("pods", out)


if __name__ == "__main__":
    unittest.main()
