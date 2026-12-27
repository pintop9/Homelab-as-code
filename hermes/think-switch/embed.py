#!/usr/bin/env python3
"""Copy think_switch.py into the think-switch ConfigMap in hermes/manifests/02-ssh-mcp.yaml (Argo CD
deploys that copy), and its sha256 onto the Deployment's pod template, so a new script restarts the pod.
Run after editing think_switch.py:  python3 hermes/think-switch/embed.py
--check only reports whether the copy is current (exit 1 if not)."""
import hashlib
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "think_switch.py"
MANIFEST = HERE.parent / "manifests" / "02-ssh-mcp.yaml"
SHA = re.compile(r'(think-switch/script-sha256: )"[^"]*"')
BLOCK = re.compile(r"(  name: think-switch\n  namespace: hermes-tools\ndata:\n  think_switch\.py: \|\n)(.*?)(---\n)", re.S)


def embedded() -> str:
    return "".join(("    " + line) if line.strip() else line for line in SRC.read_text().splitlines(True))


def render() -> str:
    text = MANIFEST.read_text()
    if not BLOCK.search(text):
        sys.exit(f"{MANIFEST}: no think-switch ConfigMap with a think_switch.py key")
    if not SHA.search(text):
        sys.exit(f"{MANIFEST}: the think-switch Deployment has no think-switch/script-sha256 annotation")
    text = BLOCK.sub(lambda m: m.group(1) + embedded() + m.group(3), text, count=1)
    return SHA.sub(lambda m: f'{m.group(1)}"{digest()}"', text, count=1)


def digest() -> str:
    """The sha256 of think_switch.py, kept on the pod template so a new script restarts the pod."""
    return hashlib.sha256(SRC.read_bytes()).hexdigest()


if __name__ == "__main__":
    new = render()
    if "--check" in sys.argv:
        sys.exit(0 if new == MANIFEST.read_text() else "think_switch.py and its copy in 02-ssh-mcp.yaml differ: "
                 "run python3 hermes/think-switch/embed.py")
    MANIFEST.write_text(new)
    print(f"copied {SRC.name} into {MANIFEST}")
