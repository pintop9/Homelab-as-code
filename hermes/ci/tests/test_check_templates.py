"""check-templates.py: catches a misspelt tool, an unknown tool server and an unapproved mutating tool.
Run: python3 -m unittest discover -s hermes/ci/tests"""
import contextlib
import importlib.util
import io
import os
import tempfile
import textwrap
import unittest
from pathlib import Path

try:
    import yaml  # noqa: F401  (check-templates.py needs PyYAML)
except ImportError:
    yaml = None

_p = Path(__file__).resolve().parent.parent / "check-templates.py"


def load():
    spec = importlib.util.spec_from_file_location("check_templates", _p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SERVER = '''
mcp = object()

@mcp.tool()
def pi_checkup() -> str: ...

@mcp.tool()
async def restart_container(name: str) -> str: ...

@mcp.tool(name="renamed_tool")
def _inner() -> str: ...

def helper(): ...
'''


def manifests(tools: str, approve: str = "", server: str = "hermes-ssh") -> dict:
    return {
        "01-modelconfig.yaml": "kind: ModelConfig\nmetadata: {name: m}\n",
        "04-agenttemplate.yaml": textwrap.dedent(f"""\
            kind: ConfigMap
            metadata: {{name: p}}
            data: {{systemPrompt: hi}}
            ---
            kind: AgentTemplate
            metadata: {{name: t}}
            spec:
              modelConfig: {{name: m}}
              systemPromptFrom: {{name: p, key: systemPrompt}}
              tools:
                - mcp:
                    server: {{kind: RemoteMCPServer, name: {server}}}
                    tools: [{tools}]
                - mcp:
                    server: {{kind: RemoteMCPServer, name: hermes-ssh}}
                    tools: [{approve or 'restart_container'}]
                    requireApproval: true
            """),
        "05-agent.yaml": "kind: Agent\nmetadata: {name: a}\nspec: {template: {ref: {name: t}}}\n",
    }


@unittest.skipIf(yaml is None, "PyYAML isn't installed")
class CheckTemplatesTests(unittest.TestCase):
    def setUp(self):
        self.ct = load()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        server = Path(self.dir.name, "server.py")
        server.write_text(SERVER)
        self.ssh = self.ct.ssh_tools(str(server))

    def run_check(self, files: dict) -> tuple[int, str]:
        m = Path(self.dir.name, "set")
        m.mkdir(exist_ok=True)
        for name, text in files.items():
            (m / name).write_text(text)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.ct.check(str(m), {"hermes-ssh", "github"}, self.ssh)
        return rc, out.getvalue()

    def test_ssh_tools_reads_decorators(self):
        self.assertEqual(self.ssh, {"pi_checkup", "restart_container", "renamed_tool"})

    def test_no_duplicate_tools(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.ct.duplicate_tools(str(Path(self.dir.name, "server.py"))), 0)
        self.assertEqual(out.getvalue(), "")

    def test_duplicate_tool_fails(self):
        server = Path(self.dir.name, "dup.py")
        server.write_text(SERVER + "\n@mcp.tool()\nasync def pi_checkup() -> str: ...\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.ct.duplicate_tools(str(server)), 1)
        self.assertIn("tool pi_checkup is defined 2 times", out.getvalue())

    def test_repo_server_has_no_duplicate_tools(self):
        root = Path(__file__).resolve().parents[3]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.ct.duplicate_tools(str(root / self.ct.SERVER_PY)), 0, out.getvalue())

    def test_good_set_passes(self):
        rc, out = self.run_check(manifests("pi_checkup, renamed_tool"))
        self.assertEqual(rc, 0, out)

    def test_misspelt_tool_fails(self):
        rc, out = self.run_check(manifests("pi_chekup"))
        self.assertEqual(rc, 1)
        self.assertIn("pi_chekup isn't an @mcp.tool()", out)

    def test_unknown_server_fails(self):
        rc, out = self.run_check(manifests("get_commit", server="githbu"))
        self.assertEqual(rc, 1)
        self.assertIn("tool server 'githbu'", out)

    def test_other_servers_tools_are_not_checked_against_server_py(self):
        rc, out = self.run_check(manifests("get_commit", server="github"))
        self.assertEqual(rc, 0, out)

    def test_mutating_tool_without_approval_fails(self):
        rc, out = self.run_check(manifests("restart_container"))
        self.assertEqual(rc, 1)
        self.assertIn("restart_container changes something", out)

    def templates(self, tools: str) -> tuple[int, str]:
        """Check a template whose tools list is the given YAML."""
        files = manifests("pi_checkup")
        head = files["04-agenttemplate.yaml"].split("  tools:\n")[0]
        files["04-agenttemplate.yaml"] = head + "  tools:\n" + tools
        self.ssh = self.ssh | {"web_confirm", "ssh_confirm"}
        m = Path(self.dir.name, "set")
        m.mkdir(exist_ok=True)
        for name, text in files.items():
            (m / name).write_text(text)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.ct.check(str(m), {"hermes-ssh", "playwright"}, self.ssh)
        return rc, out.getvalue()

    def test_confirm_tools_and_browser_navigate_need_approval(self):
        for server, tool in (("hermes-ssh", "web_confirm"), ("hermes-ssh", "ssh_confirm"), ("playwright", "browser_navigate"),
                             ("playwright", "browser_tabs"), ("playwright", "browser_evaluate")):
            block = f"    - mcp:\n        server: {{name: {server}}}\n        tools: [{tool}]\n"
            with self.subTest(tool=tool):
                for approval in ("", "        requireApproval: false\n", '        requireApproval: "false"\n'):
                    rc, out = self.templates(block + approval)
                    self.assertEqual(rc, 1, approval)
                    self.assertIn(tool, out)
                rc, out = self.templates(block + "        requireApproval: true\n")
                self.assertEqual(rc, 0, out)
                # bound with approval in one block doesn't excuse a second block without it
                rc, out = self.templates(block + "        requireApproval: true\n" + block)
                self.assertEqual(rc, 1)

    def test_a_block_without_a_tool_list_binds_everything(self):
        for server in ("hermes-ssh", "playwright"):
            rc, out = self.templates(f"    - mcp:\n        server: {{name: {server}}}\n")
            self.assertEqual(rc, 1)
            self.assertIn("lists no tools", out)

    def test_other_template_files_follow_the_approval_rule(self):
        files = manifests("pi_checkup")
        files["04a-agenttemplate-old.yaml"] = files["04-agenttemplate.yaml"].replace("pi_checkup", "browser_navigate").replace(
            "name: hermes-ssh}\n        tools: [browser_navigate]", "name: playwright}\n        tools: [browser_navigate]")
        rc, out = self.run_check(files)
        self.assertEqual(rc, 1)
        self.assertIn("browser_navigate", out)

    def test_repo_binds_a_confirm_tool_wherever_something_is_held(self):
        root = _p.parent.parent.parent
        for m in self.ct.SETS:
            for d in self.ct.docs(str(root / m), "04-agenttemplate"):
                if d.get("kind") != "AgentTemplate":
                    continue
                bound = {t for b in d["spec"].get("tools") or [] for t in b["mcp"].get("tools") or []}
                with self.subTest(template=d["metadata"]["name"]):
                    if bound & {"web_read", "http_request", "network_check"}:
                        self.assertIn("web_confirm", bound)
                    if "ssh_run" in bound:
                        self.assertIn("ssh_confirm", bound)

    def test_repo_manifests_pass(self):
        cwd = os.getcwd()
        os.chdir(_p.parent.parent.parent)
        self.addCleanup(os.chdir, cwd)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.ct.main(), 0)


if __name__ == "__main__":
    unittest.main()
