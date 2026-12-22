"""Tests for scripts/docs_check.py: what counts as out of date, and what doesn't (no false alarms)."""
import importlib.util
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("docs_check", os.path.join(HERE, "..", "docs_check.py"))
dc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dc)


class FakeRepo(unittest.TestCase):
    """A tiny git repo with one README and some code; each test writes the docs it needs."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.write(".gitignore", "venv/\nscripts/gsbot/.env\n")
        self.write("scripts/pi-deploy.sh", "#!/bin/bash\n: \"${PI_DEPLOY_HEALTH:=on}\"\n")
        self.write("scripts/gsbot/gsbot2.py", "import os\nTOKEN = os.environ.get('TELEGRAM_BOT_TOKEN')\n")
        self.write("scripts/gsbot/.env.example", "TELEGRAM_BOT_TOKEN=\n")
        self.write("pi/config/smb.conf", "[media]\n")
        self.write("docs/HOW_IT_WORKS.md", "# How it works\n\n## The 🤖 AI review & auto-merge\n\n## Setup\n## Setup\n")

    def write(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(text))

    def run_check(self, readme=None, ignore=None):
        if readme is not None:
            self.write("README.md", readme)
        if ignore is not None:
            self.write(dc.IGNORE_FILE, ignore)
        subprocess.run(["git", "init", "-q", self.root], check=True)
        subprocess.run(["git", "-C", self.root, "add", "-A"], check=True)
        return [(f["kind"], f["ref"]) for f in dc.check(dc.Repo(self.root), dc.load_ignore(self.root))]


class Finds(FakeRepo):
    def test_link_to_a_file_that_is_gone(self):
        self.assertEqual(self.run_check("See [the guide](docs/SETUP.md) and ![shot](docs/images/x.png).\n"),
                         [("link", "docs/SETUP.md"), ("link", "docs/images/x.png")])

    def test_link_to_a_section_that_was_renamed(self):
        got = self.run_check("[ok](docs/HOW_IT_WORKS.md#setup) [ok2](docs/HOW_IT_WORKS.md#setup-1) "
                             "[emoji](docs/HOW_IT_WORKS.md#the--ai-review--auto-merge) "
                             "[gone](docs/HOW_IT_WORKS.md#install)\n")
        self.assertEqual(got, [("link", "docs/HOW_IT_WORKS.md#install")])

    def test_in_page_section_link(self):
        self.assertEqual(self.run_check("# Top\n\n[up](#top) [nope](#bottom)\n"), [("link", "#bottom")])

    def test_moved_script_in_code(self):
        got = self.run_check("Run `bash scripts/deploy.sh` then:\n\n```bash\nsudo scripts/old/setup.sh --yes\n```\n")
        self.assertEqual(got, [("path", "scripts/deploy.sh"), ("path", "scripts/old/setup.sh")])

    def test_setting_no_code_reads(self):
        got = self.run_check("Set `PI_DEPLOY_HEALTH=off` or `PI_DEPLOY_LEGACY`.\n\n```\nGSBOT_OLD_FLAG=1\n```\n")
        self.assertEqual(got, [("setting", "PI_DEPLOY_LEGACY"), ("setting", "GSBOT_OLD_FLAG")])

    def test_env_example_line_no_code_reads(self):
        self.write("scripts/gsbot/.env.example", "TELEGRAM_BOT_TOKEN=\n# QBIT_SEEDBOX=off\n")
        self.assertEqual(self.run_check("# Bot\n"), [("setting", "QBIT_SEEDBOX")])


class NoFalseAlarms(FakeRepo):
    def test_things_that_are_not_repo_paths(self):
        readme = """\
            Media lives in `/mnt/HDD/appdata/plex` and `~/homelab-as-code`, the API is `api/v3/series`,
            the image is `ghcr.io/foo/bar`, the repo is `your-github-user/homelab-as-code`, logs in `/opt/logs/x.json`,
            placeholders like `scripts/<name>.sh` and `hermes/*.yaml`, a URL https://example.com/scripts/x.sh.

            ```
            docker exec -it sonarr cat /config/config.xml
            curl http://localhost:8989/api/v3/system/status
            ```
            """
        self.assertEqual(self.run_check(readme), [])

    def test_local_only_files_git_ignores(self):
        self.assertEqual(self.run_check("Edit `scripts/gsbot/.env`; the venv is `scripts/gsbot/venv/bin/python`.\n"), [])

    def test_paths_relative_to_the_doc_or_a_tree(self):
        self.write("scripts/gsbot/README.md", "Run `gsbot2.py`, see `../pi-deploy.sh` and `.env.example`.\n")
        readme = "```\n├── pi/        ← config/smb.conf\n```\n"
        self.assertEqual(self.run_check(readme), [])

    def test_names_that_are_not_settings(self):
        readme = """\
            Prints output: `echo COMPILE_OK`, `$env:HF_HOME`, `RARBG_DO_NOT_MIRROR.exe`,
            `TELEGRAM_BOT_TOKEN=123:REPLACE_ME`, `HERMES_URL=http://<PC_IP>:8083` needs HERMES_URL in prose only.

            ```
            ├── docs/HOW_IT_WORKS.md
            echo DONE_MARKER
            ```
            """
        self.assertEqual(self.run_check(readme), [("setting", "HERMES_URL")])

    def test_web_and_mail_links(self):
        self.assertEqual(self.run_check("[a](https://x.dev/a.md) [b](mailto:a@b.c) <img src=\"https://x/y.png\">\n"), [])

    def test_ignore_file(self):
        readme = "Old `scripts/legacy.sh`, gluetun's `OPENVPN_USER`, and [x](docs/GONE.md).\n"
        ignore = "# why: legacy name\npath: ^README\\.md:\\d+ scripts/legacy\\.sh$\nsetting: OPENVPN_USER$\n"
        self.assertEqual(self.run_check(readme, ignore), [("link", "docs/GONE.md")])

    def test_scoped_rule_only_covers_its_kind(self):
        self.assertEqual(self.run_check("`scripts/legacy.sh`\n", "setting: legacy\n"),
                         [("path", "scripts/legacy.sh")])


class Slug(unittest.TestCase):
    def test_like_github(self):
        self.assertEqual(dc.slug("🔄 Auto-update the Pi on merge (GitHub webhook)"),
                         "-auto-update-the-pi-on-merge-github-webhook")
        self.assertEqual(dc.slug("Rebuild a Pi: `pi-recovery-setup.sh`"), "rebuild-a-pi-pi-recovery-setupsh")
        self.assertEqual(dc.slug("**Bold** and [a link](x.md)"), "bold-and-a-link")
        self.assertEqual(dc.slug("⚙️ Settings"), "-settings")


class Since(FakeRepo):
    def test_only_new_findings(self):
        self.run_check("Old `scripts/old.sh`.\n")
        before = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, before)
        subprocess.run(["git", "-C", self.root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "a"], check=True)
        subprocess.run(["git", "clone", "-q", self.root, before], check=True)
        self.write("README.md", "Old `scripts/old.sh`, new `scripts/new.sh`.\n")
        out = os.path.join(self.root, "out.txt")
        with open(out, "w") as f, unittest.mock.patch("sys.stdout", f):
            rc = dc.main(["--root", self.root, "--since", before])
        self.assertEqual(rc, 1)
        with open(out) as f:
            text = f.read()
        self.assertIn("scripts/new.sh", text)
        self.assertNotIn("scripts/old.sh", text)
        self.assertIn("1 new out-of-date", text)


if __name__ == "__main__":
    unittest.main()
