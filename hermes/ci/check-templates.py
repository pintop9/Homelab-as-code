#!/usr/bin/env python3
"""Check that the Hermes manifests fit together (hermes/manifests, and the NPU agent overlay hermes/npu-agent).

- Every AgentTemplate reads its prompt from a ConfigMap (systemPromptFrom) that exists in
  04-agenttemplate.yaml and has that key, and has no inline systemPrompt as well.
- Every reference exists: Agent -> AgentTemplate -> ModelConfig.
- Tools that change something (on the Pi or on GitHub) are only bound in requireApproval blocks,
  so the owner's Allow tap is always needed.
- Every tool server a template binds is a RemoteMCPServer in hermes/manifests (or kagent's own),
  and every tool bound from hermes-ssh is an @mcp.tool() in hermes/ssh-mcp/server.py. A misspelt or
  renamed tool would otherwise just be missing from Hermes at runtime, with no error anywhere.
Exits 1 with a list of problems.  Run from the repo root:  python3 hermes/ci/check-templates.py
"""
import ast
import glob
import sys

import yaml

SETS = ["hermes/manifests", "hermes/npu-agent"]
# ssh_run is not here: it runs only commands its gate proves read-only and holds the rest for ssh_confirm.
MUTATING = {"ssh_confirm", "restart_container", "remove_media", "restore_media", "file_issue", "forget",
            "open_pr", "browser_click", "browser_type", "http_send"}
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


def ssh_tools(path: str = SERVER_PY) -> set[str]:
    """Names of the functions in server.py decorated with @mcp.tool() (or @mcp.tool(name=...))."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            call = dec if isinstance(dec, ast.Call) else None
            fn = call.func if call else dec
            if isinstance(fn, ast.Attribute) and fn.attr == "tool":
                named = [k.value.value for k in (call.keywords if call else [])
                         if k.arg == "name" and isinstance(k.value, ast.Constant)]
                names.add(named[0] if named else node.name)
    return names


def docs(m: str, name: str) -> list[dict]:
    with open(f"{m}/{name}.yaml", encoding="utf-8") as f:
        return [d for d in yaml.safe_load_all(f) if d]


def by_kind(items: list[dict], kind: str) -> dict[str, dict]:
    return {d["metadata"]["name"]: d for d in items if d.get("kind") == kind}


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
            if not mcp.get("requireApproval"):
                for tool in sorted(MUTATING & set(mcp.get("tools") or [])):
                    errs.append(f"{name}: {tool} changes something: bind it in a requireApproval block")
    for name, a in agents.items():
        ref = ((a["spec"].get("template") or {}).get("ref") or {}).get("name")
        if ref not in templates:
            errs.append(f"Agent {name}: template {ref!r} isn't in 04-agenttemplate.yaml")
    for e in errs:
        print("✘", m + ":", e)
    if not errs:
        print(f"✔ {m}: {len(agents)} agents, {len(templates)} templates, {len(model_configs)} model configs; "
              f"prompts found, tools exist, mutating tools need approval")
    return 1 if errs else 0


def main() -> int:
    servers, ssh = remote_servers(), ssh_tools()
    return max(check(m, servers, ssh) for m in SETS)


if __name__ == "__main__":
    sys.exit(main())
