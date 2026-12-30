"""Who gets the Pi's CPU first when it is busy: the CI tests, then copies from the offsite box, then the rest.

The test runner (scripts/ci/install-pi-runner.sh) and the offsite box sync (scripts/offsite/install.sh) each run
in their own top-level systemd slice with a CPU weight; everything else keeps systemd's default of 100."""
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER = (ROOT / "scripts" / "ci" / "install-pi-runner.sh").read_text(encoding="utf-8")
OFFSITE = (ROOT / "scripts" / "offsite" / "install.sh").read_text(encoding="utf-8")
GATE = (ROOT / "scripts" / "ci" / "install-pi-gate-runner.sh").read_text(encoding="utf-8")
DEFAULT_WEIGHT = 100


def var(text: str, name: str) -> str:
    return re.search(rf"(?m)^{name}=(\S+)", text).group(1)


def weight(text: str, key: str = "CPUWeight") -> int:
    return int(re.search(rf'"{key}=(\d+)"', text).group(1))


def unit(text: str, description: str) -> str:
    """The here-document of the unit whose Description starts with this."""
    start = text.index(f"Description={description}")
    return text[start:text.index("UNITEOF", start)]


class Order(unittest.TestCase):
    def test_tests_first_then_downloads_then_the_rest(self):
        self.assertGreater(weight(RUNNER), weight(OFFSITE))
        self.assertGreater(weight(OFFSITE), DEFAULT_WEIGHT)

    def test_gate_runners_come_before_downloads_too(self):
        # 2026-12-23: an 82 GB copy from the offsite box starved a review job until GitHub dropped the runner
        self.assertGreater(int(var(GATE, "SLICE_CPU")), weight(OFFSITE))
        self.assertRegex(var(GATE, "SLICE"), r"^[a-z]+\.slice$")
        self.assertNotIn(var(GATE, "SLICE"), (var(RUNNER, "TESTS_SLICE"), var(OFFSITE, "SLICE")))
        self.assertIn('"CPUWeight=$SLICE_CPU"', GATE)

    def test_slices_are_top_level(self):
        # "pi-tests.slice" would live inside "pi.slice" and only outweigh its own siblings there
        for name in (var(RUNNER, "TESTS_SLICE"), var(OFFSITE, "SLICE")):
            self.assertRegex(name, r"^[a-z]+\.slice$", name)
        self.assertNotEqual(var(RUNNER, "TESTS_SLICE"), var(OFFSITE, "SLICE"))


class Runner(unittest.TestCase):
    def test_runner_and_pihole_test_run_in_the_tests_slice(self):
        for description in ("GitHub Actions runner for the bot's tests", "Pi-hole"):
            if description == "Pi-hole":
                start = RUNNER.index("ExecStart=$CFG/pihole-test.sh")
                body = RUNNER[start:RUNNER.index("UNITEOF", start)]
            else:
                body = unit(RUNNER, description)
            self.assertIn("Slice=$TESTS_SLICE", body, description)
            self.assertNotIn("Nice=10", body, description)                 # no longer held back
            self.assertNotIn("IOSchedulingClass=idle", body, description)

    def test_the_memory_cap_and_sandbox_stay(self):
        body = unit(RUNNER, "GitHub Actions runner for the bot's tests")
        for line in ("MemoryMax=1G", "NoNewPrivileges=yes", "ProtectSystem=strict"):
            self.assertIn(line, body)

    def test_slice_is_written_with_the_unit_and_removed_with_it(self):
        fn = RUNNER[RUNNER.index("write_runner_unit() {"):]
        self.assertLess(fn.index("write_tests_slice"), fn.index("cat > /etc/systemd/system/$UNIT"))
        self.assertIn('rm -f "/etc/systemd/system/$TESTS_SLICE"', RUNNER)


class Offsite(unittest.TestCase):
    def test_both_units_run_in_the_downloads_slice(self):
        for description in ("Copy finished downloads from the offsite box", "Sync from the offsite box as soon as"):
            body = unit(OFFSITE, description)
            self.assertIn("Slice=$SLICE", body, description)
            self.assertNotIn("Nice=10", body, description)
            self.assertNotIn("IOSchedulingClass=idle", body, description)

    def test_watcher_is_restarted_and_the_slice_goes_on_remove(self):
        self.assertIn('systemctl restart "$WATCH_UNIT.service"', OFFSITE)     # so the new slice applies now
        removal = OFFSITE[OFFSITE.index('if [[ "${1:-}" == "--remove" ]]'):]
        self.assertIn('"/etc/systemd/system/$SLICE"', removal[:removal.index("\nfi\n")])


class SliceFiles(unittest.TestCase):
    """The slice files as the installers write them, into a folder that stands in for /etc/systemd/system."""

    def write(self, script: str) -> str:
        tmp = tempfile.mkdtemp()
        p = subprocess.run(["bash", "-c", script.replace("/etc/systemd/system", tmp)], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        files = list(Path(tmp).glob("*.slice"))
        self.assertEqual(len(files), 1)
        return str(files[0])

    def check(self, path: str, cpu: int):
        text = Path(path).read_text()
        self.assertIn("[Slice]", text)
        self.assertIn(f"CPUWeight={cpu}", text)
        self.assertIn(f"IOWeight={cpu}", text)
        if shutil.which("systemd-analyze"):
            p = subprocess.run(["systemd-analyze", "verify", path], capture_output=True, text=True)
            self.assertNotIn("Unknown", p.stderr + p.stdout)
            self.assertNotIn("Failed to parse", p.stderr + p.stdout)

    def test_tests_slice(self):
        fn = RUNNER[RUNNER.index("write_tests_slice() {"):]
        fn = fn[:fn.index("\n}\n") + 3]
        path = self.write(f"TESTS_SLICE={var(RUNNER, 'TESTS_SLICE')}\n{fn}\nwrite_tests_slice\n")
        self.check(path, weight(RUNNER))

    def test_downloads_slice(self):
        start = OFFSITE.index("printf '%s\\n' \"# scripts/offsite/install.sh")
        stmt = OFFSITE[start:OFFSITE.index("\n\n", start)]
        path = self.write(f"SLICE={var(OFFSITE, 'SLICE')}\n{stmt}\n")
        self.check(path, weight(OFFSITE))

    def test_gate_slice_keeps_its_memory_cap_and_drops_the_old_nested_slice(self):
        fn = GATE[GATE.index("write_slice() {"):]
        fn = fn[:fn.index("\n}\n") + 3]
        tmp = tempfile.mkdtemp()
        old = Path(tmp) / var(GATE, "OLD_SLICE")
        old.write_text("[Slice]\n")
        head = "".join(f"{n}={var(GATE, n)}\n" for n in ("SLICE", "OLD_SLICE", "SLICE_MEM", "SLICE_CPU"))
        script = f"systemctl() {{ [[ $1 != is-active ]]; }}\n{head}{fn}\nwrite_slice\n"
        p = subprocess.run(["bash", "-c", script.replace("/etc/systemd/system", tmp)], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        text = (Path(tmp) / var(GATE, "SLICE")).read_text()
        self.assertIn(f"CPUWeight={var(GATE, 'SLICE_CPU')}", text)
        self.assertIn(f"MemoryMax={var(GATE, 'SLICE_MEM')}", text)
        self.assertFalse(old.exists())                       # no runner in it any more: gone

    def test_scripts_parse(self):
        for script in ("scripts/ci/install-pi-runner.sh", "scripts/offsite/install.sh",
                       "scripts/ci/install-pi-gate-runner.sh"):
            self.assertEqual(subprocess.run(["bash", "-n", str(ROOT / script)]).returncode, 0, script)


if __name__ == "__main__":
    unittest.main()
