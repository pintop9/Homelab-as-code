"""recall's meaning search in server.py: ranking, fallback to the word match, output format.
Run from hermes/ssh-mcp:  python -m unittest discover -s tests
SSH and Ollama are mocked; vectors are tiny hand-made ones."""
import asyncio
import json
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402

NOTES = [
    {"id": 1, "date": "2026-11-28", "topic": "incident",
     "text": "qbittorrent stalled because gluetun lost the VPN; restarting gluetun fixed it"},
    {"id": 2, "date": "2026-11-29", "topic": "owner", "text": "The owner wants Jellyfin left alone while someone streams"},
    {"id": 3, "date": "2026-11-30", "topic": "storage", "text": "/storage/movies is a mergerfs pool over disk1 and disk2"},
]
# axis 0 = downloads/VPN, axis 1 = streaming, axis 2 = disks
VEC = {
    "search_query: downloads are stuck": [1.0, 0.1, 0.0],
    "search_document: " + NOTES[0]["text"]: [0.9, 0.0, 0.1],
    "search_document: " + NOTES[1]["text"]: [0.0, 1.0, 0.0],
    "search_document: " + NOTES[2]["text"]: [0.0, 0.0, 1.0],
}


def fake_embed(texts):
    return [server._unit(VEC[t]) for t in texts]


class RecallTests(unittest.TestCase):
    def setUp(self):
        server._vec_cache.clear()
        self.calls = []

        async def py_on(host, script, args, timeout=60, data=False):
            self.calls.append(args[0])
            if args[0] == "dump":
                return json.dumps(NOTES)
            return "#9 [general] 2026-11-01: word match result"

        self.enterContext(patch.object(server, "_py_on", py_on))
        self.enterContext(patch.object(server, "EMBED_MODEL", "nomic-embed-text"))

    def recall(self, q, topic=""):
        return asyncio.run(server.recall(q, topic))

    def test_finds_note_without_shared_words(self):
        with patch.object(server, "_embed_sync", side_effect=fake_embed):
            out = self.recall("downloads are stuck")
        self.assertTrue(out.startswith("#1 [incident] 2026-11-28: qbittorrent stalled"), out)
        self.assertNotIn("Jellyfin", out)
        self.assertNotIn("mergerfs", out)
        self.assertEqual(self.calls, ["dump"])

    def test_vectors_are_cached(self):
        with patch.object(server, "_embed_sync", side_effect=fake_embed) as emb:
            self.recall("downloads are stuck")
            self.recall("downloads are stuck")
        self.assertEqual(emb.call_count, 1)

    def test_falls_back_to_words_when_ollama_is_off(self):
        with patch.object(server, "_embed_sync", side_effect=OSError("connection refused")):
            out = self.recall("downloads are stuck")
        self.assertIn("word match result", out)
        self.assertIn("matched by words only", out)
        self.assertEqual(self.calls, ["dump", "find"])

    def test_no_match_says_so(self):
        far = dict(VEC)
        far["search_query: downloads are stuck"] = [-1.0, -1.0, -1.0]
        with patch.object(server, "_embed_sync", side_effect=lambda ts: [server._unit(far[t]) for t in ts]):
            out = self.recall("downloads are stuck")
        self.assertTrue(out.startswith("no notes match"), out)

    def test_empty_query_and_disabled_use_words(self):
        with patch.object(server, "_embed_sync", side_effect=AssertionError("must not embed")):
            self.assertIn("word match result", self.recall(""))
            with patch.object(server, "EMBED_MODEL", ""):
                out = self.recall("downloads are stuck")
        self.assertIn("word match result", out)
        self.assertNotIn("matched by words only", out)

    def test_dump_error_falls_back(self):
        async def py_on(host, script, args, timeout=60, data=False):
            self.calls.append(args[0])
            return "ERROR: SSH to pi failed" if args[0] == "dump" else "#9 [general] 2026-11-01: word match result"
        with patch.object(server, "_py_on", py_on), \
                patch.object(server, "_embed_sync", side_effect=AssertionError("must not embed")):
            out = self.recall("downloads are stuck")
        self.assertIn("word match result", out)


class NotesScriptTests(unittest.TestCase):
    def test_dump_mode(self):
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".hermes"))
            with open(os.path.join(home, ".hermes", "notes.jsonl"), "w") as f:
                f.writelines(json.dumps(n) + "\n" for n in NOTES)
            env = dict(os.environ, HOME=home, USERPROFILE=home)
            if os.name == "nt":
                self.skipTest("the notes script uses fcntl (Linux, as on the Pi)")
            out = subprocess.run([sys.executable, "-c", server._NOTES_PY, "dump", "", "storage"],
                                 capture_output=True, text=True, env=env, check=True).stdout
        self.assertEqual([n["id"] for n in json.loads(out)], [3])


if __name__ == "__main__":
    unittest.main()
