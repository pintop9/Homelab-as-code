"""hermes/build-on-pc.sh and the hermes-image step that sends the owner to it.

The script runs in a throwaway repo; `ssh` is a stub that runs the remote command here, with stub
docker and minikube, so nothing leaves the test.
"""
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[3]
WORKFLOW = (ROOT / ".github" / "workflows" / "hermes-image.yml").read_text()
IMAGE = "docker.io/someone/hermes-ssh-mcp"

STUBS = {
    "ssh": '''echo "ssh $*" >> "$LOG"
[ -z "${NO_PC:-}" ] || exit 255
while [ "$1" != omarchy ]; do shift; done; shift
HOME="$PC_HOME" exec bash -c "$*"''',
    "docker": '''echo "docker $*" >> "$LOG"
case "$1" in
  build) for last; do :; done; [ -f "$last/Dockerfile" ] ;;
  run) exit "${TESTS_RC:-0}" ;;
esac''',
    "minikube": '''echo "minikube $*" >> "$LOG"
case "$1 $2" in
  "image load") [ -n "${LOAD_LOST:-}" ] || echo "$3" >> "$PC_HOME/images" ;;
  "image ls") cat "$PC_HOME/images" ;;
esac''',
}


def workflow_step(name):
    """The shell text of a step's `run: |` block (no PyYAML on the CI runners)."""
    block = WORKFLOW.split(f"- name: {name}", 1)[1].split("run: |\n", 1)[1]
    lines = []
    for line in block.splitlines():
        if line.strip() and not line.startswith(" " * 10):
            break
        lines.append(line[10:])
    return "\n".join(lines)


class BuildOnPc(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.repo, self.pc, self.log = self.tmp / "repo", self.tmp / "pc", self.tmp / "log"
        (self.tmp / "bin").mkdir()
        self.pc.mkdir()
        (self.pc / "images").write_text("registry.k8s.io/pause:3.10\n")
        self.log.touch()
        for name, body in STUBS.items():
            f = self.tmp / "bin" / name
            f.write_text("#!/usr/bin/env bash\n" + body + "\n")
            f.chmod(0o755)
        self.env = {"PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "HOME": str(self.tmp), "LOG": str(self.log),
                    "PC_HOME": str(self.pc), "GIT_CONFIG_NOSYSTEM": "1",
                    **{f"GIT_{who}_{k}": v for who in ("AUTHOR", "COMMITTER")
                       for k, v in (("NAME", "t"), ("EMAIL", "t@example.invalid"))}}
        (self.repo / "hermes" / "manifests").mkdir(parents=True)
        (self.repo / "hermes" / "ssh-mcp").mkdir()
        shutil.copy(ROOT / "hermes" / "build-on-pc.sh", self.repo / "hermes")
        (self.repo / "hermes" / "manifests" / "02-ssh-mcp.yaml").write_text(
            f"a:\n  image: {IMAGE}:sha-0000000\nb:\n  image: {IMAGE}:sha-0000000\n")
        (self.repo / "hermes" / "ssh-mcp" / "Dockerfile").write_text("FROM scratch\n")
        self.git("init", "-q", "-b", "main")
        self.built = self.commit("tool server")
        (self.repo / "other").write_text("x")
        self.commit("something else")
        self.git("init", "-q", "--bare", str(self.tmp / "origin.git"))
        self.git("remote", "add", "origin", str(self.tmp / "origin.git"))
        self.git("push", "-q", "origin", "main")
        self.tag = f"{IMAGE}:sha-{self.built[:7]}"

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, msg):
        self.git("add", "-A")
        self.git("commit", "-qm", msg)
        return self.git("rev-parse", "HEAD")

    def build(self, *args, **env):
        p = subprocess.run(["bash", str(self.repo / "hermes" / "build-on-pc.sh"), *args], env={**self.env, **env},
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr

    def loads(self):
        return [line for line in self.log.read_text().splitlines() if line.startswith("minikube image load")]

    def leftovers(self):
        return list(self.pc.glob(".cache/hermes-build-*"))

    def test_good_build_is_loaded_once(self):
        for args in ((), (self.built[:7],)):   # no argument: the newest tool server commit, not main's newest
            with self.subTest(args=args):
                self.log.write_text("")
                (self.pc / "images").write_text("")
                rc, out = self.build(*args)
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.loads(), [f"minikube image load {self.tag}"])
                run = next(x for x in self.log.read_text().splitlines() if x.startswith("docker run"))
                self.assertIn(f"hermes-build-{self.built[:7]}:/repo:ro", run)
                self.assertIn(self.tag, run)
                self.assertIn("not live", out)
                self.assertEqual(out.count(f"{IMAGE}:sha-0000000 -> sha-{self.built[:7]}"), 2, out)
                self.assertEqual(self.leftovers(), [])

    def test_failing_tests_stop_the_load(self):
        rc, out = self.build(TESTS_RC="1")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("docker run", self.log.read_text())
        self.assertEqual(self.loads(), [])
        self.assertIn("tests failed", out)
        self.assertEqual(self.leftovers(), [])

    def test_load_that_did_not_arrive_is_an_error(self):
        rc, out = self.build(LOAD_LOST="1")
        self.assertNotEqual(rc, 0, out)
        self.assertNotIn("not live", out)

    def test_tag_already_there_stops(self):
        (self.pc / "images").write_text(self.tag + "\n")
        rc, out = self.build()
        self.assertEqual(rc, 0, out)
        self.assertIn("already", out)
        self.assertNotIn("docker build", self.log.read_text())
        self.assertEqual(self.loads(), [])

    def test_image_main_already_names_needs_no_merge(self):
        f = self.repo / "hermes" / "manifests" / "02-ssh-mcp.yaml"
        f.write_text(f.read_text().replace("0000000", self.built[:7]))
        self.commit("pin")
        self.git("push", "-q", "origin", "main")
        (self.pc / "images").write_text(self.tag + "\n")
        rc, out = self.build()
        self.assertEqual(rc, 0, out)
        self.assertIn("already names this image", out)
        self.assertNotIn("merge a PR", out)

    def test_bad_commit_never_reaches_ssh(self):
        self.git("checkout", "-q", "-b", "side")
        (self.repo / "other").write_text("y")
        side = self.commit("not on main")
        for arg in ("main; touch x", "main", "--help", "", "deadbeef", side):
            with self.subTest(arg=arg):
                rc, out = self.build(arg)
                self.assertNotEqual(rc, 0, out)
                self.assertIn("✘", out)
                self.assertEqual(self.log.read_text(), "")
        self.assertFalse((self.repo / "x").exists())

    def test_waiting_step_is_green_when_the_manifests_image_has_this_code(self):
        manifest = self.repo / "hermes" / "manifests" / "02-ssh-mcp.yaml"
        manifest.write_text(f"image: {IMAGE}:sha-{self.built[:7]}\n")
        same = self.commit("pin")
        (self.repo / "hermes" / "ssh-mcp" / "Dockerfile").write_text("FROM scratch\n# changed\n")
        for sha, want in ((same, 0), (self.commit("new tool server code"), 1)):
            p = subprocess.run(["bash", "-eo", "pipefail", "-c", workflow_step("Waiting for GitHub's runners")], cwd=self.repo,
                               env={**self.env, "GITHUB_EVENT_NAME": "push", "GITHUB_STEP_SUMMARY": "/dev/null", "GITHUB_SHA": sha},
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, want, p.stdout + p.stderr)

    def test_pc_off(self):
        rc, out = self.build(NO_PC="1")
        self.assertNotEqual(rc, 0)
        self.assertIn("can't reach the PC", out)


class HermesImageWorkflow(unittest.TestCase):
    def waiting_step(self, event):
        p = subprocess.run(["bash", "-eo", "pipefail", "-c", workflow_step("Waiting for GitHub's runners")],
                           env={"PATH": os.environ["PATH"], "GITHUB_EVENT_NAME": event, "GITHUB_STEP_SUMMARY": "/dev/null",
                                "GITHUB_SHA": "0123456789abcdef0123456789abcdef01234567"},
                           capture_output=True, text=True)
        # ci_switch.py finds the waiting run by this title
        self.assertIn("::warning title=Waiting for GitHub's runners::", p.stdout)
        return p.returncode, p.stdout

    def test_not_built_on_main_is_a_failure(self):
        for event in ("push", "workflow_dispatch"):
            rc, out = self.waiting_step(event)
            self.assertNotEqual(rc, 0, event)
            self.assertRegex(out, r"(?m)^::error::.*NOT built.*bash hermes/build-on-pc\.sh 0123456\b")

    def test_a_pull_request_stays_green(self):
        rc, out = self.waiting_step("pull_request")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("::error::", out)

    def test_pc_tests_use_the_images_python(self):
        step = workflow_step("Compile and tool server tests (the PC's runner; uv's own Python)")
        line = next((x for x in step.splitlines() if x.startswith("py=")), "")
        self.assertTrue(line, "the step doesn't read the version from the Dockerfile")
        self.assertNotRegex(step, r"--python 3\.")
        docker = ROOT / "hermes" / "ssh-mcp"
        def read(cwd):
            return subprocess.run(["bash", "-c", line + '\necho "$py"'], cwd=cwd, capture_output=True, text=True).stdout.strip()
        want = re.search(r"FROM python:(\d+\.\d+)", (docker / "Dockerfile").read_text()).group(1)
        self.assertEqual(read(docker), want)
        with tempfile.TemporaryDirectory() as d:
            pathlib.Path(d, "Dockerfile").write_text("# FROM python:3.1-old\nFROM python:3.15-slim\n")
            self.assertEqual(read(d), "3.15")


if __name__ == "__main__":
    unittest.main()
