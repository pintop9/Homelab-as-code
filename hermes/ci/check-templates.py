#!/usr/bin/env python3
"""Check that the Hermes manifests fit together (hermes/manifests, and the NPU agent overlay hermes/npu-agent).

- Every AgentTemplate reads its prompt from a ConfigMap (systemPromptFrom) that exists in
  04-agenttemplate.yaml and has that key, and has no inline systemPrompt as well.
- Every reference exists: Agent -> AgentTemplate -> ModelConfig.
- Tools that change something (on the Pi or on GitHub) or reach outside the home network are only bound
  in requireApproval blocks, so the owner's Allow tap is always needed. This holds for every
  *agenttemplate*.yaml, and every browser tool that isn't on a short list needs approval too.
- Every tool server a template binds is a RemoteMCPServer in hermes/manifests (or kagent's own),
  and every tool bound from hermes-ssh is an @mcp.tool() in hermes/ssh-mcp/server.py. A misspelt or
  renamed tool would otherwise just be missing from Hermes at runtime, with no error anywhere.
- No tool is defined twice in server.py: the MCP server serves the first copy and drops the second
  with only a log warning.
Exits 1 with a list of problems.  Run from the repo root:  python3 hermes/ci/check-templates.py
"""
import ast
import glob
import sys

import yaml

SETS = ["hermes/manifests", "hermes/npu-agent"]
# ssh_run is not here: it runs only commands its gate proves read-only and holds the rest for ssh_confirm.
# web_read, http_request and network_check aren't either: they hold outside requests for web_confirm.
MUTATING = {"ssh_confirm", "restart_container", "remove_media", "restore_media", "file_issue", "forget",
            "open_pr", "browser_click", "browser_type", "browser_navigate", "http_send", "web_confirm"}
# The only Playwright tools that may run without approval: they look at the page that is already open.
BROWSER_FREE = {"browser_find", "browser_close", "browser_snapshot", "browser_wait_for"}
# Tool servers that come with kagent itself (its Helm chart), not from hermes/manifests.
KAGENT_SERVERS = {"kagent-tool-server"}
SERVER_PY = "hermes/ssh-mcp/server.py"


def remote_servers() -> set[str]:
    """Names of the RemoteMCPServers that hermes/manifests deploys (Argo CD), plus kagent's own."""
    names = set(KAGENT_SERVERS)
    for path in glob.glob("hermes/manifests/*.yaml"):
        with open(path, encoding="utf-8") as f:
            names |= {d["metadata"]["name"] for d in yaml.safe_load_all(f)
                      if d and d.get("kind") == "RemoteMCPServer"}
    return names


def tool_defs(path: str = SERVER_PY) -> list[tuple[str, int]]:
    """(tool name, line) for each function in server.py decorated with @mcp.tool() (or @mcp.tool(name=...))."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    defs = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            call = dec if isinstance(dec, ast.Call) else None
            fn = call.func if call else dec
            if isinstance(fn, ast.Attribute) and fn.attr == "tool":
                named = [k.value.value for k in (call.keywords if call else [])
                         if k.arg == "name" and isinstance(k.value, ast.Constant)]
                defs.append((named[0] if named else node.name, node.lineno))
    return sorted(defs, key=lambda d: d[1])


def ssh_tools(path: str = SERVER_PY) -> set[str]:
    """Names of the tools server.py defines."""
    return {name for name, _ in tool_defs(path)}


def duplicate_tools(path: str = SERVER_PY) -> int:
    """A tool name defined twice: the MCP server keeps the FIRST one and only logs a warning, so the later,
    usually newer, copy is dead code while the prompt may describe it. Returns the number of duplicates."""
    lines: dict[str, list[int]] = {}
    for name, line in tool_defs(path):
        lines.setdefault(name, []).append(line)
    dups = {n: ls for n, ls in lines.items() if len(ls) > 1}
    for n, ls in sorted(dups.items()):
        print(f"✘ {path}: tool {n} is defined {len(ls)} times (lines {', '.join(map(str, ls))}); "
              f"only the first is served: keep one")
    return len(dups)


def docs(m: str, name: str) -> list[dict]:
    with open(f"{m}/{name}.yaml", encoding="utf-8") as f:
        return [d for d in yaml.safe_load_all(f) if d]


def by_kind(items: list[dict], kind: str) -> dict[str, dict]:
    return {d["metadata"]["name"]: d for d in items if d.get("kind") == kind}


def approval_errors(path: str) -> list[str]:
    """Tools an AgentTemplate in this file binds without the approval they need."""
    with open(path, encoding="utf-8") as f:
        templates = by_kind([d for d in yaml.safe_load_all(f) if d], "AgentTemplate")
    errs = []
    for name, t in templates.items():
        for block in t["spec"].get("tools") or []:
            mcp = block.get("mcp") or {}
            if not mcp or mcp.get("requireApproval") is True:
                continue
            server, tools = (mcp.get("server") or {}).get("name"), set(mcp.get("tools") or [])
            if not tools:
                errs.append(f"{name}: a {server} block without approval lists no tools, which binds all of them")
            need = tools & MUTATING
            if server == "playwright":
                need |= tools - BROWSER_FREE
            errs += [f"{name}: {tool} changes something or reaches outside: bind it in a requireApproval block"
                     for tool in sorted(need)]
    return errs


def check(m: str, servers: set[str], ssh: set[str]) -> int:
    model_configs = by_kind(docs(m, "01-modelconfig"), "ModelConfig")
    t_docs = docs(m, "04-agenttemplate")
    config_maps = by_kind(t_docs, "ConfigMap")
    templates = by_kind(t_docs, "AgentTemplate")
    agents = by_kind(docs(m, "05-agent"), "Agent")
    errs = []

    for name, t in templates.items():
        spec = t["spec"]
        if "systemPrompt" in spec:
            errs.append(f"{name}: inline systemPrompt; keep the prompt in a ConfigMap (systemPromptFrom)")
        ref = spec.get("systemPromptFrom") or {}
        prompt = (config_maps.get(ref.get("name")) or {}).get("data", {}).get(ref.get("key"), "")
        if not prompt.strip():
            errs.append(f"{name}: systemPromptFrom {ref} isn't a non-empty ConfigMap key in 04-agenttemplate.yaml")
        mc = (spec.get("modelConfig") or {}).get("name")
        if mc not in model_configs:
            errs.append(f"{name}: modelConfig {mc!r} isn't in 01-modelconfig.yaml")
        for block in spec.get("tools") or []:
            mcp = block.get("mcp") or {}
            server = (mcp.get("server") or {}).get("name")
            if mcp and server not in servers:
                errs.append(f"{name}: tool server {server!r} isn't a RemoteMCPServer in hermes/manifests")
            if server == "hermes-ssh":
                for tool in sorted(set(mcp.get("tools") or []) - ssh):
                    errs.append(f"{name}: {tool} isn't an @mcp.tool() in {SERVER_PY} (misspelt or renamed?)")
    for name, a in agents.items():
        ref = ((a["spec"].get("template") or {}).get("ref") or {}).get("name")
        if ref not in templates:
            errs.append(f"Agent {name}: template {ref!r} isn't in 04-agenttemplate.yaml")
    for path in sorted(glob.glob(f"{m}/*agenttemplate*.yaml")):
        errs += approval_errors(path)
    for e in errs:
        print("✘", m + ":", e)
    if not errs:
        print(f"✔ {m}: {len(agents)} agents, {len(templates)} templates, {len(model_configs)} model configs; "
              f"prompts found, tools exist, mutating tools need approval")
    return 1 if errs else 0


def main() -> int:
    servers, ssh = remote_servers(), ssh_tools()
    rc = max(check(m, servers, ssh) for m in SETS)
    return 1 if duplicate_tools() else rc


if __name__ == "__main__":
    sys.exit(main())
