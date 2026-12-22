"""playbook(topic) in server.py and the topic index in Hermes's prompt.
Run from hermes/ssh-mcp:  python -m unittest discover -s tests
The playbooks are the detailed per-topic steps that used to sit in the fixed prompt; these tests keep
the prompt's index, the playbook files and the tool bindings in step."""
import os
import re
import sys
import unittest

import yaml

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import server  # noqa: E402

TEMPLATE = os.path.join(HERE, "..", "manifests", "04-agenttemplate.yaml")


def _template():
    with open(TEMPLATE, encoding="utf-8") as f:
        docs = [d for d in yaml.safe_load_all(f) if d]
    prompt = next(d for d in docs if d["metadata"]["name"] == "hermes-prompt")["data"]["systemPrompt"]
    hermes = next(d for d in docs if d["kind"] == "AgentTemplate" and d["metadata"]["name"] == "hermes-it")
    bound = set()
    for block in hermes["spec"].get("tools") or []:
        bound |= set((block.get("mcp") or {}).get("tools") or [])
    return prompt, bound


def _index(prompt):
    """Topic names listed under PLAYBOOKS: in the prompt ("- storage: ...")."""
    block = prompt.split("PLAYBOOKS:", 1)[1].split("These rules hold", 1)[0]
    return re.findall(r"^- ([a-z]+): ", block, re.M)


class PlaybookTests(unittest.TestCase):
    def test_every_topic_returns_its_text(self):
        topics = server._playbook_topics()
        self.assertGreaterEqual(len(topics), 10)
        for t in topics:
            text = server.playbook(t)
            self.assertFalse(text.startswith("ERROR"), t)
            self.assertGreater(len(text), 100, t)

    def test_aliases_case_and_spaces(self):
        self.assertEqual(server.playbook("Storage"), server.playbook("storage"))
        self.assertEqual(server.playbook(" disks "), server.playbook("storage"))
        self.assertEqual(server.playbook("VPN"), server.playbook("network"))
        self.assertEqual(server.playbook("file_issue"), server.playbook("issues"))
        self.assertEqual(server.playbook("media_apps"), server.playbook("downloads"))

    def test_unknown_topic_lists_the_topics(self):
        out = server.playbook("cooking")
        self.assertTrue(out.startswith("ERROR"))
        for t in server._playbook_topics():
            self.assertIn(t, out)

    def test_topic_never_becomes_a_path(self):
        for bad in ("../server", "../../etc/passwd", "/etc/passwd", "playbooks/storage", "", None):
            self.assertTrue(server.playbook(bad).startswith("ERROR"), bad)

    def test_prompt_index_matches_the_files(self):
        prompt, _ = _template()
        self.assertEqual(sorted(_index(prompt)), server._playbook_topics())

    def test_playbook_is_bound_without_approval(self):
        with open(TEMPLATE, encoding="utf-8") as f:
            docs = [d for d in yaml.safe_load_all(f) if d]
        hermes = next(d for d in docs if d["kind"] == "AgentTemplate" and d["metadata"]["name"] == "hermes-it")
        free = set()
        for block in hermes["spec"]["tools"]:
            mcp = block.get("mcp") or {}
            if not mcp.get("requireApproval"):
                free |= set(mcp.get("tools") or [])
        self.assertIn("playbook", free)

    def test_playbooks_only_name_tools_hermes_has(self):
        _, bound = _template()
        for t in server._playbook_topics():
            calls = set(re.findall(r"\b([a-z_]+)\((?:[a-z_]+=|\))", server.playbook(t)))
            self.assertEqual(calls - bound, set(), t)

    def test_prompt_stays_small(self):
        # The fixed prompt is re-read on every model call; the playbooks moved ~14k chars out of it.
        prompt, _ = _template()
        self.assertLess(len(prompt), 16000)


if __name__ == "__main__":
    unittest.main()
