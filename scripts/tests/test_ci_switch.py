"""Tests for scripts/ci_switch.py: when GitHub's runners and Codex's GitHub review count as out or back."""
import importlib.util
import json
import re
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "ci_switch", Path(__file__).resolve().parents[1] / "ci_switch.py")
cs = importlib.util.module_from_spec(SPEC)
sys.modules["ci_switch"] = cs
SPEC.loader.exec_module(cs)

BILLING = ("The job was not started because recent account payments have failed or your spending "
           "limit needs to be increased. Please check the 'Billing & plans' section in your settings")


def job(labels, *, runner="", steps=0, conclusion="failure", jid=1, when="2026-12-16T11:40:48Z"):
    return {"id": jid, "labels": labels, "runner_name": runner, "steps": [{}] * steps,
            "conclusion": conclusion, "completed_at": when, "started_at": when}


class HostedJobState(unittest.TestCase):
    def test_refused_for_billing(self):
        self.assertEqual(cs.hosted_job_state(job(["ubuntu-24.04"]), lambda: [{"message": BILLING}]), "blocked")

    def test_ran_on_github(self):
        j = job(["windows-latest"], runner="GitHub Actions 12", steps=4, conclusion="failure")
        self.assertEqual(cs.hosted_job_state(j, lambda: self.fail("no annotations needed")), "open")

    def test_self_hosted_job_says_nothing(self):
        self.assertIsNone(cs.hosted_job_state(job(["self-hosted", "linux", "pc-ci"]), lambda: [{"message": BILLING}]))

    def test_other_failure_says_nothing(self):
        self.assertIsNone(cs.hosted_job_state(job(["ubuntu-latest"]), lambda: [{"message": "cancelled"}]))

    def test_skipped_job_says_nothing(self):
        self.assertIsNone(cs.hosted_job_state(job(["ubuntu-latest"], conclusion="skipped"), lambda: []))


def comment(body, when, upd=None, who=cs.CODEX_BOT):
    return {"user": {"login": who}, "body": body, "created_at": when, "updated_at": upd or when}


def state(status):
    return ("<!-- codex-pull-request-review-summary --> <!-- codex-review-state:v1 "
            + json.dumps({"code_review": {"commit_sha": "abc", "status": status}}) + " -->")


class CodexEvidence(unittest.TestCase):
    LIMIT = "You have reached your Codex usage limits for code reviews."

    def test_limit_notice_is_newest(self):
        ev = cs.codex_evidence([comment(self.LIMIT, "2026-12-16T18:51:47Z"),
                                comment(state("failed"), "2026-12-16T18:51:45Z"),
                                comment(state("completed"), "2026-12-13T01:00:00Z")])
        self.assertEqual(ev, ("limited", "2026-12-16T18:51:47Z"))

    def test_finished_review_after_the_limit(self):
        ev = cs.codex_evidence([comment(state("completed"), "2026-12-17T09:00:00Z", "2026-12-17T09:05:00Z"),
                                comment(self.LIMIT, "2026-12-16T18:51:47Z")])
        self.assertEqual(ev, ("open", "2026-12-17T09:05:00Z"))

    def test_others_and_unfinished_reviews_ignored(self):
        self.assertIsNone(cs.codex_evidence([comment(self.LIMIT, "2026-12-17T00:00:00Z", who="your-github-user"),
                                             comment(state("in_progress"), "2026-12-17T00:00:00Z")]))


class Decide(unittest.TestCase):
    def test_switches_off_and_back(self):
        self.assertEqual(cs.decide("on", ("blocked", "2026-12-16T12:00:00Z"), "", "blocked", "open"), "off")
        self.assertEqual(cs.decide("off", ("open", "2026-12-17T12:00:00Z"), "2026-12-16T12:00:00Z", "blocked", "open"), "on")

    def test_evidence_older_than_the_last_change_is_ignored(self):
        # set by hand after the refusal: it sticks until something new happens
        self.assertIsNone(cs.decide("on", ("blocked", "2026-12-16T12:00:00Z"), "2026-12-16T13:00:00Z", "blocked", "open"))

    def test_same_state_no_change(self):
        self.assertIsNone(cs.decide("off", ("blocked", "2026-12-17T12:00:00Z"), "2026-12-16T12:00:00Z", "blocked", "open"))
        self.assertIsNone(cs.decide("on", ("open", "2026-12-17T12:00:00Z"), "", "blocked", "open"))
        self.assertIsNone(cs.decide("on", None, "", "blocked", "open"))


class FakeRepo(cs.Repo):
    """A Repo whose GitHub is a dict of path -> JSON; records writes."""

    def __init__(self, routes):
        super().__init__("o/r")
        self.routes = routes
        self.writes = []
        self._default_branch = "main"
        self._tmp = tempfile.TemporaryDirectory()
        self.pad_state = Path(self._tmp.name) / "pad-cancelled.json"
        self.pc_state = Path(self._tmp.name) / "pc-cancelled.json"

    def mark_mine(self, *run_ids):
        self._save_pad_cancelled({str(i): "2099-01-01T00:00:00+00:00" for i in run_ids})

    def api(self, path, method="GET", fields=None):
        if method != "GET":
            self.writes.append((method, path, fields))
            return None
        for prefix, val in self.routes.items():
            if path.startswith(prefix):
                return val
        raise cs.GhError("not found", 404)


def run(rid, *, event="pull_request", pr=7, sha="s1", conclusion="failure", branch="feat"):
    return {"id": rid, "name": "wf", "run_number": rid, "event": event, "head_sha": sha, "head_branch": branch,
            "status": "completed", "conclusion": conclusion, "updated_at": "2026-12-16T11:41:00Z",
            "pull_requests": [{"number": pr}] if pr else []}


class Reruns(unittest.TestCase):
    def repo(self, runs, jobs, ann, prs=({"number": 7, "head": {"sha": "s1"}},)):
        routes = {"pulls?state=open": list(prs)}
        for wf in cs.SWITCHED:
            routes[f"actions/workflows/{wf}/runs"] = {"workflow_runs": runs if wf == "compose-smoke.yml" else []}
        for rid, js in jobs.items():
            routes[f"actions/runs/{rid}/jobs"] = {"jobs": js}
        for jid, a in ann.items():
            routes[f"check-runs/{jid}/annotations"] = a
        return FakeRepo(routes)

    def test_refused_run_of_open_pr_is_found(self):
        r = self.repo([run(1)], {1: [job(["ubuntu-24.04"], jid=11)]}, {11: [{"message": BILLING}]})
        self.assertEqual([x["id"] for x in r.rerun_candidates("refused")], [1])

    def test_only_newest_run_per_pr_and_only_its_head(self):
        r = self.repo([run(2, sha="s1"), run(1, sha="s0")],
                      {2: [job(["ubuntu-24.04"], jid=21)], 1: [job(["ubuntu-24.04"], jid=11)]},
                      {21: [{"message": BILLING}], 11: [{"message": BILLING}]})
        self.assertEqual([x["id"] for x in r.rerun_candidates("refused")], [2])
        stale = self.repo([run(3, sha="old")], {3: [job(["ubuntu-24.04"], jid=31)]}, {31: [{"message": BILLING}]})
        self.assertEqual(stale.rerun_candidates("refused"), [])

    def test_real_failure_is_not_rerun(self):
        r = self.repo([run(1)], {1: [job(["ubuntu-24.04"], jid=11, runner="GitHub Actions 3", steps=5)]}, {})
        self.assertEqual(r.rerun_candidates("refused"), [])

    def test_deferred_runs_on_main_and_open_prs(self):
        pc = ["self-hosted", "linux", "pc-ci"]
        r = self.repo([run(5, conclusion="success"), run(4, event="push", pr=None, branch="main", sha="m1",
                                                         conclusion="success")],
                      {5: [job(pc, jid=51, conclusion="success")], 4: [job(pc, jid=41, conclusion="success")]},
                      {51: [{"title": cs.DEFERRED_TITLE}], 41: [{"title": cs.DEFERRED_TITLE}]})
        self.assertEqual(sorted(x["id"] for x in r.rerun_candidates("deferred")), [4, 5])

    def test_full_pc_run_is_not_deferred(self):
        pc = ["self-hosted", "linux", "pc-ci"]
        r = self.repo([run(5, conclusion="success")], {5: [job(pc, jid=51, conclusion="success")]}, {51: []})
        self.assertEqual(r.rerun_candidates("deferred"), [])

    def test_failed_main_run_that_waits_is_deferred_not_refused(self):
        """hermes-image fails on main when it couldn't build; a run whose tests failed has no such note."""
        pc = ["self-hosted", "linux", "pc-ci"]
        waits, broken = [{"title": cs.DEFERRED_TITLE}, {"message": "not built"}], [{"message": "tests failed"}]

        def main_run(jobs, ann, **kw):
            kw = {"event": "push", "pr": None, "branch": "main", "sha": "m1", **kw}
            return self.repo([run(6, **kw)], {6: jobs}, ann)

        for event in ("push", "workflow_dispatch"):
            r = main_run([job(pc, jid=61, steps=9), job(["ubuntu-latest"], jid=62, conclusion="skipped")],
                         {61: waits}, event=event)
            self.assertEqual([x["id"] for x in r.rerun_candidates("deferred")], [6], event)
            self.assertEqual(r.rerun_candidates("refused"), [], event)
        for name, r in {
            "failed for another reason": main_run([job(pc, jid=61, steps=5)], {61: broken}),
            "one of two failed jobs waits": main_run([job(pc, jid=61), job(pc, jid=62)], {61: waits, 62: broken}),
            "cancelled": main_run([job(pc, jid=61, conclusion="cancelled")], {61: waits}, conclusion="cancelled"),
            "a PR": main_run([job(pc, jid=61)], {61: waits}, event="pull_request", pr=7, sha="s1", branch="feat"),
        }.items():
            self.assertEqual(r.rerun_candidates("deferred"), [], name)
            self.assertEqual(r.rerun_candidates("refused"), [], name)


class Ticks(unittest.TestCase):
    def test_hosted_goes_off_on_a_refusal(self):
        routes = {"actions/variables/HOSTED_CI": None,
                  "pulls?state=open": []}
        r = FakeRepo(routes)
        r.var = lambda name: ("", "")
        r.hosted_evidence = lambda since: ("blocked", "2026-12-16T11:40:48Z")
        r.rerun_candidates = lambda kind: []
        cs.notify = lambda text, dry=False: None
        # The production fallback is 72 hours; pin it so this test doesn't expire as the calendar moves.
        with mock.patch.object(cs, "iso_ago", return_value="2026-12-16T00:00:00Z"):
            cs.hosted_tick(r, status_only=False)
        self.assertIn(("POST", "actions/variables", {"name": "HOSTED_CI", "value": "off"}), r.writes)

    def test_hosted_off_probes_when_due(self):
        r = FakeRepo({f"actions/workflows/{cs.PROBE_WORKFLOW}/runs": {"workflow_runs": [
            {"status": "completed", "created_at": "2026-12-01T00:00:00Z"}]}})
        r.var = lambda name: ("off", "2026-12-16T12:00:00Z")
        r.hosted_evidence = lambda since: None
        cs.hosted_tick(r, status_only=False)
        self.assertEqual(r.writes, [("POST", f"actions/workflows/{cs.PROBE_WORKFLOW}/dispatches", {"ref": "main"})])

    def test_hosted_off_waits_for_a_running_probe(self):
        r = FakeRepo({f"actions/workflows/{cs.PROBE_WORKFLOW}/runs": {"workflow_runs": [
            {"status": "queued", "created_at": "2026-12-01T00:00:00Z"}]}})
        r.var = lambda name: ("off", "2026-12-16T12:00:00Z")
        r.hosted_evidence = lambda since: None
        cs.hosted_tick(r, status_only=False)
        self.assertEqual(r.writes, [])


PAD = ["self-hosted", "linux", cs.PAD_LABEL]
PI = ["self-hosted", "linux", "pi"]


def runner(status, labels=("self-hosted", "linux", cs.PAD_LABEL)):
    return {"status": status, "labels": [{"name": l} for l in labels]}


def pad_job(labels, status="queued", conclusion=None, runner_name="", jid=90):
    return {"id": jid, "name": cs.PAD_JOB, "labels": labels, "status": status, "conclusion": conclusion,
            "runner_name": runner_name}

LOST = [{"message": "The self-hosted runner: pad-ci-npulaptop-1 lost communication with the server."}]


class PadSwitch(unittest.TestCase):
    def setUp(self):
        self.sent = []
        cs.notify = lambda text, dry=False: self.sent.append(text)

    def repo(self, var, runners, runs=(), jobs=None, prs=({"number": 7, "head": {"sha": "s1"}},), ann=None):
        routes = {"actions/runners": {"runners": list(runners)}, "pulls?state=open": list(prs),
                  f"actions/workflows/{cs.PAD_WORKFLOW}/runs": {"workflow_runs": list(runs)}}
        for jid, a in (ann or {}).items():
            routes[f"check-runs/{jid}/annotations"] = a
        for rid, js in (jobs or {}).items():
            routes[f"actions/runs/{rid}/jobs"] = {"jobs": js}
        r = FakeRepo(routes)
        r.var = lambda name: var
        r.wait_completed = lambda run_id, seconds=0: True
        return r

    def test_nothing_before_npulaptop_is_set_up(self):
        r = self.repo(("", ""), [runner("online", ("self-hosted", "linux", "pi"))])
        cs.pad_tick(r, status_only=False)
        self.assertEqual(r.writes, [])

    def test_goes_on_when_npulaptop_is_online(self):
        r = self.repo(("", ""), [runner("online")])
        cs.pad_tick(r, status_only=False)
        self.assertEqual(r.writes, [("POST", "actions/variables", {"name": "PAD_CI", "value": "on"})])

    def test_stays_on_while_online(self):
        r = self.repo(("on", "2026-12-18T00:00:00Z"), [runner("offline"), runner("online")])
        cs.pad_tick(r, status_only=False)
        self.assertEqual(r.writes, [])

    def test_goes_off_and_moves_a_waiting_check_to_the_pi(self):
        waiting = dict(run(3, conclusion=None), status="in_progress")
        r = self.repo(("on", "2026-12-18T00:00:00Z"), [runner("offline")], [waiting],
                      {3: [pad_job(PAD), {"name": "lists", "labels": PI, "status": "completed"}]})
        cs.pad_tick(r, status_only=False)
        self.assertEqual(r.writes, [
            ("PATCH", "actions/variables/PAD_CI", {"name": "PAD_CI", "value": "off"}),
            ("POST", "actions/runs/3/cancel", None),
            ("POST", "actions/runs/3/rerun", None)])
        self.assertIn("Started 1", self.sent[-1])

    def test_cancelled_waiting_check_is_started_again_later(self):
        cancelled = run(4, conclusion="cancelled")
        r = self.repo(("off", "2026-12-18T00:00:00Z"), [runner("offline")], [cancelled],
                      {4: [pad_job(PAD, status="completed", conclusion="cancelled")]})
        r.mark_mine(4)
        cs.pad_tick(r, status_only=False)
        self.assertEqual(r.writes, [("POST", "actions/runs/4/rerun", None)])
        self.assertEqual(r.pad_cancelled(), {})   # started again: forgotten

    def test_check_you_cancelled_by_hand_is_left_alone(self):
        cancelled = run(4, conclusion="cancelled")
        for state in (("on", "2026-12-18T00:00:00Z"), ("off", "2026-12-18T00:00:00Z")):
            r = self.repo(state, [runner("online" if state[0] == "on" else "offline")], [cancelled],
                          {4: [pad_job(PAD, status="completed", conclusion="cancelled")]})
            cs.pad_tick(r, status_only=False)
            self.assertEqual([w for w in r.writes if "runs/" in w[1]], [])

    def test_check_the_switch_cancelled_is_started_again_even_at_the_attempt_limit(self):
        cancelled = dict(run(4, conclusion="cancelled"), run_attempt=3)
        r = self.repo(("off", "2026-12-18T00:00:00Z"), [runner("offline")], [cancelled],
                      {4: [pad_job(PAD, status="completed", conclusion="cancelled")]})
        r.mark_mine(4)
        cs.pad_tick(r, status_only=False)
        self.assertEqual(r.writes, [("POST", "actions/runs/4/rerun", None)])

    def test_cancel_is_remembered_until_the_check_starts_again(self):
        waiting = dict(run(3, conclusion=None), status="in_progress")
        r = self.repo(("on", "2026-12-18T00:00:00Z"), [runner("offline")], [waiting], {3: [pad_job(PAD)]})
        r.wait_completed = lambda run_id, seconds=0: False   # the cancel takes longer than this tick
        cs.pad_tick(r, status_only=False)
        self.assertIn("3", r.pad_cancelled())
        self.assertNotIn(("POST", "actions/runs/3/rerun", None), r.writes)

    def test_check_that_ran_on_npulaptop_or_the_pi_is_left_alone(self):
        ran = run(5, conclusion="cancelled")
        on_pi = dict(run(6, pr=8, sha="s2", conclusion=None), status="queued")
        r = self.repo(("off", "2026-12-18T00:00:00Z"), [runner("offline")], [ran, on_pi],
                      {5: [pad_job(PAD, status="completed", conclusion="cancelled", runner_name="pad-ci-x-1")],
                       6: [pad_job(PI)]},
                      prs=({"number": 7, "head": {"sha": "s1"}}, {"number": 8, "head": {"sha": "s2"}}))
        cs.pad_tick(r, status_only=False)
        self.assertEqual(r.writes, [])

    def test_stays_on_while_online_and_leaves_waiting_checks(self):
        waiting = dict(run(3, conclusion=None), status="queued")
        r = self.repo(("on", "2026-12-18T00:00:00Z"), [runner("online")], [waiting], {3: [pad_job(PAD)]})
        cs.pad_tick(r, status_only=False)
        self.assertEqual(r.writes, [])

    def test_leftover_cancelled_check_is_started_again_once_npulaptop_is_back(self):
        cancelled = run(4, conclusion="cancelled")
        r = self.repo(("off", "2026-12-18T00:00:00Z"), [runner("online")], [cancelled],
                      {4: [pad_job(PAD, status="completed", conclusion="cancelled")]})
        r.mark_mine(4)
        cs.pad_tick(r, status_only=False)
        self.assertEqual(r.writes, [
            ("PATCH", "actions/variables/PAD_CI", {"name": "PAD_CI", "value": "on"}),
            ("POST", "actions/runs/4/rerun", None)])

    def test_check_lost_mid_job_on_npulaptop_is_started_again(self):
        lost = run(8, conclusion="failure")
        r = self.repo(("on", "2026-12-18T00:00:00Z"), [runner("offline")], [lost],
                      {8: [pad_job(PAD, status="completed", conclusion="failure", runner_name="pad-ci-npulaptop-1", jid=81)]},
                      ann={81: LOST})
        cs.pad_tick(r, status_only=False)
        self.assertEqual(r.writes, [
            ("PATCH", "actions/variables/PAD_CI", {"name": "PAD_CI", "value": "off"}),
            ("POST", "actions/runs/8/rerun", None)])

    def test_real_failure_on_npulaptop_is_not_started_again(self):
        failed = run(9, conclusion="failure")
        r = self.repo(("on", "2026-12-18T00:00:00Z"), [runner("online")], [failed],
                      {9: [pad_job(PAD, status="completed", conclusion="failure", runner_name="pad-ci-npulaptop-1", jid=91)]},
                      ann={91: [{"message": "Process completed with exit code 1."}]})
        cs.pad_tick(r, status_only=False)
        self.assertEqual(r.writes, [])

    def test_lost_check_is_left_after_three_attempts(self):
        lost = dict(run(10, conclusion="failure"), run_attempt=3)
        r = self.repo(("off", "2026-12-18T00:00:00Z"), [runner("offline")], [lost],
                      {10: [pad_job(PAD, status="completed", conclusion="failure", runner_name="pad-ci-npulaptop-1", jid=101)]},
                      ann={101: LOST})
        cs.pad_tick(r, status_only=False)
        self.assertEqual(r.writes, [])

    def test_superseded_run_is_not_started_again(self):
        old = dict(run(7, sha="old", conclusion=None), status="queued")
        r = self.repo(("off", "2026-12-18T00:00:00Z"), [runner("offline")], [old], {7: [pad_job(PAD)]})
        cs.pad_tick(r, status_only=False)
        self.assertEqual(r.writes, [])


class PcSwitch(unittest.TestCase):
    """PC_CI: with NpuLaptop off, the scripts check goes to the PC's pc-ci runners, not the Pi's one."""
    PC = ["self-hosted", "linux", cs.PC_LABEL]

    def setUp(self):
        self.sent = []
        cs.notify = lambda text, dry=False: self.sent.append(text)

    def repo(self, pc_ci, runners, runs=(), jobs=None, maintenance=""):
        routes = {"actions/runners": {"runners": list(runners)},
                  "pulls?state=open": [{"number": 7, "head": {"sha": "s1"}}],
                  f"actions/workflows/{cs.PAD_WORKFLOW}/runs": {"workflow_runs": list(runs)}}
        for rid, js in (jobs or {}).items():
            routes[f"actions/runs/{rid}/jobs"] = {"jobs": js}
        r = FakeRepo(routes)
        r.var = lambda name: (maintenance, "2026-12-18T00:00:00Z") if name == "MAINTENANCE" else pc_ci
        r.wait_completed = lambda run_id, seconds=0: True
        return r

    def test_nothing_before_the_pc_has_runners(self):
        r = self.repo(("", ""), [runner("online")])            # only NpuLaptop's
        cs.pc_tick(r, status_only=False)
        self.assertEqual(r.writes, [])

    def test_dependabots_runners_do_not_count(self):
        r = self.repo(("", ""), [runner("online", ("self-hosted", "linux", "pc-ci-dep"))])
        cs.pc_tick(r, status_only=False)
        self.assertEqual(r.writes, [])

    def test_goes_on_when_a_pc_runner_is_online(self):
        r = self.repo(("", ""), [runner("offline", self.PC), runner("online", self.PC)])
        cs.pc_tick(r, status_only=False)
        self.assertEqual(r.writes, [("POST", "actions/variables", {"name": "PC_CI", "value": "on"})])

    def test_status_changes_nothing(self):
        r = self.repo(("", ""), [runner("online", self.PC)])
        cs.pc_tick(r, status_only=True)
        self.assertEqual(r.writes, [])

    def test_goes_off_and_moves_a_waiting_check_off_the_pc(self):
        waiting = dict(run(3, conclusion=None), status="in_progress")
        r = self.repo(("on", "2026-12-18T00:00:00Z"), [runner("offline", self.PC)], [waiting],
                      {3: [pad_job(self.PC)]})
        cs.pc_tick(r, status_only=False)
        self.assertEqual(r.writes, [
            ("PATCH", "actions/variables/PC_CI", {"name": "PC_CI", "value": "off"}),
            ("POST", "actions/runs/3/cancel", None),
            ("POST", "actions/runs/3/rerun", None)])
        self.assertIn("Started 1", self.sent[-1])
        self.assertEqual(r.pad_cancelled(), {})                # NpuLaptop's own list is untouched

    def test_maintenance_pc_counts_as_away(self):
        waiting = dict(run(3, conclusion=None), status="in_progress")
        r = self.repo(("on", "2026-12-18T00:00:00Z"), [runner("online", self.PC)], [waiting],
                      {3: [pad_job(self.PC)]}, maintenance="pc,hermes")
        cs.pc_tick(r, status_only=False)
        self.assertEqual(r.writes[0], ("PATCH", "actions/variables/PC_CI", {"name": "PC_CI", "value": "off"}))
        self.assertIn(("POST", "actions/runs/3/rerun", None), r.writes)

    def test_check_waiting_for_npulaptop_is_not_the_pcs_to_move(self):
        waiting = dict(run(3, conclusion=None), status="in_progress")
        r = self.repo(("off", "2026-12-18T00:00:00Z"), [runner("offline", self.PC)], [waiting],
                      {3: [pad_job(PAD)]})
        cs.pc_tick(r, status_only=False)
        self.assertEqual(r.writes, [])

    def test_waiting_lists_or_secrets_job_is_moved_too(self):
        for name in ("secrets", "lists"):
            waiting = dict(run(3, conclusion=None), status="in_progress")
            job = dict(pad_job(self.PC), name=name)
            done = {"name": "scripts", "labels": self.PC, "status": "completed", "conclusion": "success",
                    "runner_name": "pc-ci-x-1", "id": 91}
            r = self.repo(("on", "2026-12-18T00:00:00Z"), [runner("offline", self.PC)], [waiting], {3: [done, job]})
            cs.pc_tick(r, status_only=False)
            self.assertIn(("POST", "actions/runs/3/cancel", None), r.writes, name)
            self.assertIn(("POST", "actions/runs/3/rerun", None), r.writes, name)

    def test_npulaptop_still_only_rescues_scripts(self):
        waiting = dict(run(3, conclusion=None), status="in_progress")
        r = self.repo(("on", "2026-12-18T00:00:00Z"), [], [waiting], {3: [dict(pad_job(PAD), name="lists")]})
        self.assertEqual(r.pad_stranded(), [])
        self.assertEqual([st for _, st in r.pad_stranded(cs.PC_LABEL)], [])    # a pad-ci job isn't the PC's

    def test_lists_and_secrets_follow_the_pc_switch(self):
        text = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "pi-checks.yml").read_text()
        for name in ("secrets", "lists"):
            body = text.split(f"\n  {name}:\n", 1)[1]
            line = next(ln for ln in body.splitlines() if ln.strip().startswith("runs-on:"))
            self.assertIn("vars.PC_CI == 'on' && !contains(vars.MAINTENANCE, 'pc')", line, name)
            self.assertNotIn("pad-ci", line, name)                 # NpuLaptop takes scripts only
            self.assertLess(line.index('"pc-ci"'), line.rindex('"pi"'), name)
            self.assertIn("pc-ci-dep", line, name)                 # Dependabot's PRs as before

    def fallback_repo(self, run_, jobs, minutes_ago, pc_ci=("on", "2026-12-18T00:00:00Z"), online=False):
        """A checks.yml run waiting for the PC: its helm job queued minutes_ago."""
        when = (cs.dt.datetime.now(cs.dt.timezone.utc) - cs.dt.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        routes = {"actions/runners": {"runners": [runner("online" if online else "offline", self.PC)]},
                  "pulls?state=open": [{"number": 7, "head": {"sha": "s1"}}],
                  "actions/workflows/checks.yml/runs": {"workflow_runs": [run_]}}
        routes[f"actions/runs/{run_['id']}/jobs"] = {"jobs": [dict(j, created_at=when) for j in jobs]}
        r = FakeRepo(routes)
        r.var = lambda name: ("", "") if name == "MAINTENANCE" else pc_ci
        r.wait_completed = lambda run_id, seconds=0: True
        return r

    def test_pc_only_check_waiting_15_minutes_moves_to_the_pi(self):
        waiting = dict(run(21, conclusion=None), status="queued")
        helm = dict(pad_job(self.PC, jid=211), name="helm")
        r = self.fallback_repo(waiting, [helm], minutes_ago=20)
        cs.pc_tick(r, status_only=False)
        self.assertEqual(r.writes, [
            ("PATCH", "actions/variables/PC_CI", {"name": "PC_CI", "value": "off"}),
            ("POST", "actions/runs/21/cancel", None),
            ("POST", "actions/runs/21/rerun", None)])
        self.assertIn("Started 1", self.sent[-1])

    def test_pc_only_check_waits_15_minutes_first(self):
        waiting = dict(run(22, conclusion=None), status="queued")
        r = self.fallback_repo(waiting, [dict(pad_job(self.PC), name="terraform")], minutes_ago=5,
                               pc_ci=("off", "2026-12-18T00:00:00Z"))
        cs.pc_tick(r, status_only=False)
        self.assertEqual(r.writes, [])

    def test_pc_only_check_waits_while_the_pc_is_online(self):
        waiting = dict(run(23, conclusion=None), status="queued")
        r = self.fallback_repo(waiting, [dict(pad_job(self.PC), name="helm")], minutes_ago=60, online=True)
        cs.pc_tick(r, status_only=False)
        self.assertEqual(r.writes, [])

    def test_push_to_main_stays_on_the_pc(self):
        waiting = dict(run(24, event="push", branch="main", pr=None, conclusion=None), status="queued")
        r = self.fallback_repo(waiting, [dict(pad_job(self.PC), name="helm")], minutes_ago=60,
                               pc_ci=("off", "2026-12-18T00:00:00Z"))
        r._default_branch = "main"
        cs.pc_tick(r, status_only=False)
        self.assertEqual(r.writes, [])

    def test_pwsh_is_not_moved(self):
        waiting = dict(run(25, conclusion=None), status="queued")
        r = self.fallback_repo(waiting, [dict(pad_job(self.PC), name="pwsh")], minutes_ago=60,
                               pc_ci=("off", "2026-12-18T00:00:00Z"))
        cs.pc_tick(r, status_only=False)
        self.assertEqual(r.writes, [])

    def test_pc_only_checks_follow_pc_ci_off_to_the_pi_on_prs(self):
        wf = Path(__file__).resolve().parents[2] / ".github" / "workflows"
        for f, name in (("checks.yml", "helm"), ("checks.yml", "terraform"), ("bot-check.yml", "compile"), ("checks.yml", "pwsh")):
            body = (wf / f).read_text().split(f"\n  {name}:\n", 1)[1]
            line = next(ln for ln in body.splitlines() if ln.strip().startswith("runs-on:"))
            self.assertIn("pc-ci-dep", line, name)                    # Dependabot's PRs as before
            if name == "pwsh":                                         # PowerShell is on the PC only
                self.assertNotIn('"pi"', line)
                continue
            self.assertIn("github.event_name == 'pull_request' && vars.PC_CI == 'off'", line, name)
            self.assertLess(line.index('"pi"'), line.rindex('"pc-ci"'), name)   # the PC stays the default
            self.assertEqual(cs.PC_FALLBACK[f].count(name), 1)

    def test_the_pis_runner_lets_the_pc_only_checks_in(self):
        text = (Path(__file__).resolve().parents[1] / "ci" / "install-pi-runner.sh").read_text()
        hook = text.split("<<'HOOKEOF'", 1)[1].split("\nHOOKEOF", 1)[0]
        for f in cs.PC_FALLBACK:
            self.assertIn(f'"$GITHUB_REPOSITORY/.github/workflows/{f}@"*) ;;', hook)
        self.assertIn('*) echo "Pi runner: refused event', hook)            # still PRs and manual runs only

    def test_workflow_tries_npulaptop_then_the_pc_then_the_pi(self):
        text = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "pi-checks.yml").read_text()
        line = next(ln for ln in text.splitlines() if "runs-on:" in ln and "PC_CI" in ln)
        self.assertLess(line.index("pad-ci"), line.index('"pc-ci"'))
        self.assertLess(line.index('"pc-ci"'), line.rindex('"pi"'))
        self.assertIn("vars.PC_CI == 'on' && !contains(vars.MAINTENANCE, 'pc')", line)


class NetworkBlips(unittest.TestCase):
    """2026-12-26: one connection reset by GitHub ended the run as a failed service."""
    RESET = 'Get "https://api.github.com/x": read: connection reset by peer'

    def gh(self, *answers, method="GET", waits=(5, 15)):
        """gh_api() against `gh` answers of (exit code, stdout, stderr); returns (result or error, calls, waits)."""
        done = [mock.Mock(returncode=rc, stdout=out, stderr=err) for rc, out, err in answers]
        with mock.patch.object(cs.subprocess, "run", side_effect=done) as run_, \
                mock.patch.object(cs, "RETRY_WAITS", list(waits)), \
                mock.patch.object(cs.time, "sleep") as sleep:
            try:
                got = cs.gh_api("x", method=method)
            except cs.GhError as e:
                got = e
        return got, run_.call_count, [c.args[0] for c in sleep.call_args_list]

    def test_a_read_is_tried_again(self):
        self.assertEqual(self.gh((1, "", self.RESET), (0, '{"a": 1}', "")), ({"a": 1}, 2, [5]))

    def test_it_gives_up_when_the_line_stays_down(self):
        got, calls, waits = self.gh(*[(1, "", self.RESET)] * 3)
        self.assertIsInstance(got, cs.GhError)
        self.assertEqual((calls, waits), (3, [5, 15]))

    def test_an_answer_from_github_or_a_write_is_not_repeated(self):
        self.assertEqual(self.gh((1, "", "gh: Not Found (HTTP 404)"))[1:], (1, []))
        self.assertEqual(self.gh((1, "", self.RESET), method="PATCH")[1:], (1, []))

    def test_no_line_at_all_is_one_message_not_a_traceback(self):
        with mock.patch.object(cs, "repo_slug", return_value="o/r"), \
                mock.patch.object(cs, "gh_api", side_effect=cs.GhError(self.RESET)), \
                mock.patch("sys.stderr") as err:
            self.assertEqual(cs.main([]), 1)
        self.assertIn("can't be reached", "".join(str(c.args[0]) for c in err.write.call_args_list))


class Maintenance(unittest.TestCase):
    WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"

    def test_words(self):
        self.assertEqual(cs.maintenance_words("pc, Hermes,,pad"), ["pc", "hermes", "pad"])
        self.assertEqual(cs.maintenance_words(""), [])

    def test_every_job_on_the_pcs_runners_can_be_paused(self):
        # a job that can land on pc-ci (not only Dependabot's pc-ci-dep) must be skipped by MAINTENANCE=pc,
        # or it waits in the queue for a PC that's being reinstalled. Read the job headers as text so this
        # test needs no YAML package on the runner.
        missing = []
        job_re = re.compile(r"(?ms)^  ([A-Za-z0-9_-]+):\n((?:^(?:    |    #|\s*$).*\n?)*)")
        for f in sorted(self.WORKFLOWS.glob("*.yml")):
            for name, body in job_re.findall(f.read_text(encoding="utf-8")):
                runs = re.search(r"(?m)^    runs-on:\s*(.+)$", body)
                # "pc-ci-dep" is Dependabot's fresh runner, not the PC runner this check is about.
                if not runs or not re.search(r"(?<![\w-])pc-ci(?![\w-])", runs.group(1)):
                    continue
                head = body.split("\n    steps:", 1)[0]
                if "MAINTENANCE" not in head and not re.search(r"(?m)^    needs:", head):
                    missing.append(f"{f.name}:{name}")
        self.assertEqual(missing, [])

    def test_hermes_health_and_pad_listen(self):
        self.assertIn("'hermes'", (self.WORKFLOWS / "hermes-health.yml").read_text())
        self.assertIn("MAINTENANCE, 'pad'", (self.WORKFLOWS / "pi-checks.yml").read_text())


if __name__ == "__main__":
    unittest.main()
