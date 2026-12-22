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

    def test_repo_manifests_pass(self):
        cwd = os.getcwd()
        os.chdir(_p.parent.parent.parent)
        self.addCleanup(os.chdir, cwd)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.ct.main(), 0)


if __name__ == "__main__":
    unittest.main()
