"""/updates: reads safe-update.sh's state files; new events go to the /alerts history once."""
import json
import os
import tempfile
import unittest
from unittest import mock

import updates_view as uv


def _ev(ts, svc, result, reason="", old="sha256:" + "a" * 64, new="sha256:" + "b" * 64):
    return {"ts": ts, "run": "r1", "service": svc, "result": result, "reason": reason,
            "image": f"img/{svc}:latest", "old_id": old, "new_id": new, "old_digest": "", "new_digest": ""}


class UpdatesViewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.seen = os.path.join(self.dir, "seen.json")
        self.patches = [mock.patch.object(uv, "STATE_DIR", self.dir),
                        mock.patch.object(uv, "SEEN_FILE", self.seen)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _write(self, events, last=None, good=None, log=""):
        with open(os.path.join(self.dir, "history.jsonl"), "w") as fh:
            fh.write("\n".join(json.dumps(e) for e in events) + "\n")
        if last is not None:
            with open(os.path.join(self.dir, "last-run.json"), "w") as fh:
                json.dump(last, fh)
        if good is not None:
            with open(os.path.join(self.dir, "known-good.json"), "w") as fh:
                json.dump(good, fh)
        with open(os.path.join(self.dir, "updates.log"), "w") as fh:
            fh.write(log)

    def test_nothing_ran_yet(self):
        self.assertIn("No safe update has run yet", uv.home_text())
        self.assertIn("Empty", uv.log_text())
        self.assertIn("Nothing recorded", uv.images_text())

    def test_home_shows_last_run_and_changes(self):
        self._write([_ev("2026-12-03T03:10:00+0000", "sonarr", "unchanged"),
                     _ev("2026-12-03T03:11:00+0000", "radarr", "updated"),
                     _ev("2026-12-03T03:12:00+0000", "pihole", "rolled_back", "DNS lookup through Pi-hole failed")],
                    last={"run": "r1", "start": "2026-12-03T03:10:00+0000", "result": "rolled_back",
                          "updated": ["radarr"], "unchanged": ["sonarr"], "failed": "pihole",
                          "reason": "DNS lookup through Pi-hole failed"})
        text = uv.home_text()
        self.assertIn("rolled back", text)
        self.assertIn("radarr updated aaaaaaaaaaaa → bbbbbbbbbbbb", text)
        self.assertIn("pihole", text)
        self.assertNotIn("sonarr updated", text)          # unchanged isn't a change
        self.assertLess(text.index("pihole: new image"), text.index("radarr updated"))  # newest first

    def test_log_is_escaped(self):
        self._write([], log="2026-12-03 03:11:00  radarr  updated  a → b <x>\n")
        self.assertIn("&lt;x&gt;", uv.log_text())

    def test_images(self):
        self._write([], good={"radarr": {"current": {"id": "sha256:" + "c" * 64, "digest": "", "since": "2026-12-03T03:11:00+0000"},
                                         "previous": {"id": "sha256:" + "d" * 64, "digest": ""}}})
        text = uv.images_text()
        self.assertIn("cccccccccccc", text)
        self.assertIn("before: dddddddddddd", text)

    def test_alerts_once_and_not_replayed_on_first_start(self):
        self._write([_ev("2026-12-03T03:11:00+0000", "radarr", "updated")])
        events, latest = uv.new_events(uv._seen())          # first start: nothing replayed
        self.assertEqual(events, [])
        uv._save_seen(latest)
        self._write([_ev("2026-12-03T03:11:00+0000", "radarr", "updated"),
                     _ev("2026-12-03T03:12:00+0000", "pihole", "rolled_back", "x"),
                     _ev("2026-12-03T03:12:30+0000", "sonarr", "unchanged")])
        events, latest = uv.new_events(uv._seen())
        self.assertEqual([e["service"] for e in events], ["pihole"])
        uv._save_seen(latest)
        self.assertEqual(uv.new_events(uv._seen())[0], [])


if __name__ == "__main__":
    unittest.main()
