import asyncio
import unittest
from types import SimpleNamespace

from telegram.ext import ApplicationHandlerStop

import owner_gate


def upd(user_id):
    return SimpleNamespace(effective_user=None if user_id is None else SimpleNamespace(id=user_id))


class AllowedTests(unittest.TestCase):
    def test_owner_passes_others_dropped(self):
        self.assertTrue(owner_gate.allowed(upd(42), owner_id=42))
        self.assertFalse(owner_gate.allowed(upd(7), owner_id=42))
        self.assertFalse(owner_gate.allowed(upd(None), owner_id=42))

    def test_no_owner_set_lets_everyone_in(self):
        self.assertTrue(owner_gate.allowed(upd(7), owner_id=0))

    def test_gate_stops_strangers(self):
        old = owner_gate.OWNER_ID
        owner_gate.OWNER_ID = 42
        try:
            with self.assertRaises(ApplicationHandlerStop):
                asyncio.run(owner_gate.gate(upd(7), None))
            asyncio.run(owner_gate.gate(upd(42), None))   # no exception
        finally:
            owner_gate.OWNER_ID = old


class ContainerNameTests(unittest.TestCase):
    def test_real_names_pass(self):
        for n in ("plex", "qbittorrent", "kagent-db", "my_app.1"):
            self.assertTrue(owner_gate.safe_container_name(n), n)

    def test_shell_tricks_rejected(self):
        for n in ("", "x; rm -rf ~", "$(id)", "a b", "`id`", "-H", "a|b", "x\nid"):
            self.assertFalse(owner_gate.safe_container_name(n), repr(n))


if __name__ == "__main__":
    unittest.main()
