import unittest
from unittest import mock

import streamguard as sg


class FreezeTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.states = {"kometa": "true false", "bazarr": "true true"}   # bazarr: paused by someone else
        sg._state["frozen"] = []

    def fake(self, *args):
        self.calls.append(args)
        if args[0] == "inspect":
            return (0, self.states[args[1]]) if args[1] in self.states else (1, "No such container")
        if args[0] in ("pause", "unpause"):
            self.states[args[1]] = "true " + ("true" if args[0] == "pause" else "false")
        return 0, ""

    def test_pauses_running_ones_and_leaves_others_paused_alone(self):
        with mock.patch.object(sg, "PAUSE", ["kometa", "bazarr", "gone"]), \
             mock.patch.object(sg, "_docker", self.fake):
            self.assertEqual(sg._freeze_on(), ["kometa"])
            self.assertEqual(sg._state["frozen"], ["kometa"])
            self.assertEqual(sg._freeze_off(), ["kometa"])
        self.assertNotIn(("unpause", "bazarr"), self.calls)
        self.assertEqual(sg._state["frozen"], [])
        self.assertEqual(self.states["bazarr"], "true true")

    def test_restarted_container_is_paused_again(self):
        with mock.patch.object(sg, "PAUSE", ["kometa"]), mock.patch.object(sg, "_docker", self.fake):
            sg._freeze_on()
            self.states["kometa"] = "true false"           # docker restart: running, not paused
            self.assertEqual(sg._freeze_on(), ["kometa"])
        self.assertEqual(sg._state["frozen"], ["kometa"])
        self.assertEqual(self.states["kometa"], "true true")

    def test_unpause_failure_is_retried(self):
        sg._state["frozen"] = ["kometa"]
        self.states["kometa"] = "true true"

        def failing(*a):
            self.calls.append(a)
            return (0, self.states["kometa"]) if a[0] == "inspect" else (1, "err")

        with mock.patch.object(sg, "_docker", failing):
            self.assertEqual(sg._freeze_off(), [])
        self.assertIn(("unpause", "kometa"), self.calls)
        self.assertEqual(sg._state["frozen"], ["kometa"])
        with mock.patch.object(sg, "_docker", self.fake):    # next round works
            self.assertEqual(sg._freeze_off(), ["kometa"])
        self.assertEqual(sg._state["frozen"], [])

    def test_docker_hiccup_keeps_a_paused_container_on_the_list(self):
        sg._state["frozen"] = ["kometa"]
        with mock.patch.object(sg, "_docker", lambda *a: (1, "Cannot connect to the Docker daemon")):
            self.assertEqual(sg._freeze_off(), [])
        self.assertEqual(sg._state["frozen"], ["kometa"])

    def test_removed_container_is_dropped(self):
        sg._state["frozen"] = ["gone"]
        with mock.patch.object(sg, "_docker", self.fake):
            self.assertEqual(sg._freeze_off(), [])
        self.assertEqual(sg._state["frozen"], [])


if __name__ == "__main__":
    unittest.main()


class NullFrozenState(unittest.TestCase):
    """2026-12-12: stream_state.json held "frozen": null. _freeze_on paused bazarr, then crashed
    ("argument of type 'NoneType' is not iterable") before recording it, so it was never unpaused
    and blocked the next deploy (docker can't recreate a paused container)."""

    def setUp(self):
        self.states = {"bazarr": "true false"}

    def fake(self, *args):
        if args[0] == "inspect":
            return 0, self.states[args[1]]
        if args[0] in ("pause", "unpause"):
            self.states[args[1]] = "true " + ("true" if args[0] == "pause" else "false")
        return 0, ""

    def test_null_frozen_is_recorded_and_undone(self):
        sg._state["frozen"] = None
        with mock.patch.object(sg, "PAUSE", ["bazarr"]), mock.patch.object(sg, "_docker", self.fake):
            self.assertEqual(sg._freeze_on(), ["bazarr"])
            self.assertEqual(sg._state["frozen"], ["bazarr"])
            self.assertEqual(sg._freeze_off(), ["bazarr"])
        self.assertEqual(self.states["bazarr"], "true false")

    def test_load_turns_null_into_empty(self):
        import json, os, tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump({"frozen": None, "boost_saved": None, "paused": False}, fh)
        try:
            with mock.patch.object(sg, "STATE_FILE", fh.name):
                sg._load()
        finally:
            os.unlink(fh.name)
        self.assertEqual(sg._state["frozen"], [])
        self.assertEqual(sg._state["boost_saved"], {})
