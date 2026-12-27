"""💾 State files are written only when their content changes (statefile.py): a round that
changes nothing leaves the file alone (same inode, same mtime), a change is still written
whole through a temp file, and a missing or broken file is always written."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import statefile

OLD = 1_000_000_000          # an mtime far in the past: any rewrite would move it


class WriteJson(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.file = os.path.join(self.dir, "x_state.json")

    def _age(self):
        os.utime(self.file, (OLD, OLD))
        st = os.stat(self.file)
        return st.st_ino, st.st_mtime

    def _stat(self):
        st = os.stat(self.file)
        return st.st_ino, st.st_mtime

    def _text(self):
        with open(self.file, encoding="utf-8") as fh:
            return fh.read()

    def test_same_data_leaves_the_file_alone(self):
        self.assertTrue(statefile.write_json(self.file, {"a": 1, "b": [1, 2]}))
        before = self._age()
        self.assertFalse(statefile.write_json(self.file, {"a": 1, "b": [1, 2]}))
        self.assertEqual(self._stat(), before)
        self.assertEqual(self._text(), '{"a": 1, "b": [1, 2]}')

    def test_changed_data_is_written(self):
        statefile.write_json(self.file, {"a": 1})
        ino, mtime = self._age()
        self.assertTrue(statefile.write_json(self.file, {"a": 2}))
        self.assertEqual(self._text(), '{"a": 2}')
        self.assertNotEqual(self._stat(), (ino, mtime))   # a new file swapped in

    def test_missing_file_is_written(self):
        self.assertTrue(statefile.write_json(self.file, {}))
        self.assertEqual(self._text(), "{}")

    def test_corrupt_file_is_written(self):
        for junk in (b'{"a": 1', b"\xff\xfe not text"):
            with open(self.file, "wb") as fh:
                fh.write(junk)
            self.assertTrue(statefile.write_json(self.file, {"a": 1}))
            self.assertEqual(self._text(), '{"a": 1}')

    def test_format_matches_json_dump_so_old_files_count_as_unchanged(self):
        with open(self.file, "w") as fh:            # how gsbot2.save_json wrote it before
            json.dump({"plex_up": True, "ro_mounts": []}, fh, indent=2)
        before = self._age()
        self.assertFalse(statefile.write_json(self.file, {"plex_up": True, "ro_mounts": []}, indent=2))
        self.assertEqual(self._stat(), before)
        self.assertEqual(self._text(), '{\n  "plex_up": true,\n  "ro_mounts": []\n}')

    def test_written_through_a_temp_file(self):
        real = os.replace
        with patch.object(statefile.os, "replace", side_effect=real) as rep, \
                patch.object(statefile.os, "fsync") as fs:
            statefile.write_json(self.file, {"a": 1}, fsync=True)
            rep.assert_called_once_with(self.file + ".tmp", self.file)
            self.assertEqual(fs.call_count, 1)
            statefile.write_json(self.file, {"a": 1}, fsync=True)    # unchanged: nothing at all
            self.assertEqual(rep.call_count, 1)
            self.assertEqual(fs.call_count, 1)
        self.assertFalse(os.path.exists(self.file + ".tmp"))

    def test_no_fsync_unless_asked(self):
        with patch.object(statefile.os, "fsync") as fs:
            statefile.write_json(self.file, {"a": 1})
        fs.assert_not_called()

    def test_bad_data_keeps_the_old_file(self):
        statefile.write_json(self.file, {"a": 1})
        with self.assertRaises(TypeError):
            statefile.write_json(self.file, {"a": object()})
        self.assertEqual(self._text(), '{"a": 1}')

    def test_ignored_key_alone_does_not_write(self):
        statefile.write_json(self.file, {"last": 100, "strikes": {}})
        before = self._age()
        self.assertFalse(statefile.write_json(self.file, {"last": 200, "strikes": {}}, ignore=("last",)))
        self.assertEqual(self._stat(), before)
        self.assertTrue(statefile.write_json(self.file, {"last": 300, "strikes": {"plex": 1}}, ignore=("last",)))
        self.assertEqual(self._text(), '{"last": 300, "strikes": {"plex": 1}}')


class Writers(unittest.TestCase):
    """The timer jobs' own savers go through it."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.file = os.path.join(self.dir, "state.json")

    def _mtime_after_aging(self):
        os.utime(self.file, (OLD, OLD))
        return os.stat(self.file).st_mtime

    def test_alert_state_quiet_round(self):
        import gsbot2
        with patch.object(gsbot2, "ALERT_STATE_FILE", self.file):
            gsbot2.save_alert_state({"plex_up": True}, lambda k: k == "plex_up")
            mtime = self._mtime_after_aging()
            gsbot2.save_alert_state({"plex_up": True}, lambda k: k == "plex_up")
            self.assertEqual(os.stat(self.file).st_mtime, mtime)
            gsbot2.save_alert_state({"plex_up": False}, lambda k: k == "plex_up")
            self.assertNotEqual(os.stat(self.file).st_mtime, mtime)
        with open(self.file) as fh:
            self.assertEqual(json.load(fh), {"plex_up": False})

    def test_freezewatch_quiet_round_keeps_the_file_strikes_write_it(self):
        import freezewatch as fw
        ok = {"answered": True, "detail": "", "reason": ""}
        frozen = {"answered": False, "detail": "", "reason": ""}
        with patch.object(fw, "STATE_FILE", self.file):
            state = {}
            fw.decide(state, {"sonarr": ok}, 1000.0, interval=120)
            fw._save(state)
            mtime = self._mtime_after_aging()
            state = fw._load()
            fw.decide(state, {"sonarr": ok}, 1120.0, interval=120)    # only "last" moved
            fw._save(state)
            self.assertEqual(os.stat(self.file).st_mtime, mtime)
            state = fw._load()
            fw.decide(state, {"sonarr": frozen}, 1240.0, interval=120)
            fw._save(state)
            self.assertNotEqual(os.stat(self.file).st_mtime, mtime)
            self.assertEqual(fw._load()["strikes"], {"sonarr": 1})
            self.assertEqual(fw._load()["last"], 1240.0)
            mtime = self._mtime_after_aging()
            state = fw._load()
            fw.decide(state, {"sonarr": ok}, 1360.0, interval=120)    # strikes cleared: a change
            fw._save(state)
            self.assertNotEqual(os.stat(self.file).st_mtime, mtime)
            self.assertEqual(fw._load()["strikes"], {})


if __name__ == "__main__":
    unittest.main()
