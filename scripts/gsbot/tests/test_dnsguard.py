"""🧱 Pi-hole guard (dnsguard.py): checks, the alert after 2 bad checks, one alert, "back" after."""
import asyncio
import socket
import struct
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import dnsguard

NOW = 1_800_000_000.0
DAY = 86400
OK = {"ok": True, "rcode": "NOERROR", "addrs": ["172.17.0.3"], "error": ""}
NX = {"ok": False, "rcode": "NXDOMAIN", "addrs": [], "error": ""}
SILENT = {"ok": False, "rcode": "", "addrs": [], "error": "no answer"}


def _st(local=OK, outside=OK, blocking=True, updated=NOW - 2 * DAY, container="running"):
    return {"container": container, "server": "127.0.0.1:53", "outside_name": "cloudflare.com",
            "local": local, "outside": outside, "blocking": blocking,
            "gravity": {"updated": updated, "count": 123456}, "checked": NOW}


def _keys(st):
    return [p["key"] for p in dnsguard.problems(st, NOW, 14)]


class Parsing(unittest.TestCase):
    # outputs copied from pihole/pihole:2026.11.0
    def test_blocking(self):
        self.assertIs(dnsguard.parse_blocking(0, "true\n"), True)
        self.assertIs(dnsguard.parse_blocking(0, "false\n"), False)
        self.assertIsNone(dnsguard.parse_blocking(1, "Error: No such container: pihole"))
        self.assertIsNone(dnsguard.parse_blocking(0, ""))

    def test_gravity(self):
        out = ("antigravity_count|0\ngravity_count|0\ngravity_restored|false\n"
               "updated|1797009390\nversion|21\n")
        self.assertEqual(dnsguard.parse_gravity(0, out), {"updated": 1797009390, "count": 0})
        self.assertEqual(dnsguard.parse_gravity(1, "oops"), {"updated": None, "count": None})

    def test_container(self):
        self.assertEqual(dnsguard.parse_container(0, "true\n"), "running")
        self.assertEqual(dnsguard.parse_container(0, "false\n"), "stopped")
        self.assertEqual(dnsguard.parse_container(1, "Error: No such object: pihole"), "missing")

    def test_server(self):
        self.assertEqual(dnsguard.split_server("127.0.0.1:53"), ("127.0.0.1", 53))
        self.assertEqual(dnsguard.split_server("10.0.0.2"), ("10.0.0.2", 53))
        self.assertEqual(dnsguard.split_server("[::1]:5353"), ("::1", 5353))

    def test_answer(self):
        q = dnsguard.build_query("pi.hole", 0x1234)
        # reply: same id, QR+RD+RA, 1 question, 1 answer (pointer to the name) A 172.17.0.3
        reply = (struct.pack(">HHHHHH", 0x1234, 0x8180, 1, 1, 0, 0) + q[12:]
                 + b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 2, 4) + bytes([172, 17, 0, 3]))
        self.assertEqual(dnsguard.parse_answer(reply, 0x1234), ("NOERROR", ["172.17.0.3"]))
        self.assertIsNone(dnsguard.parse_answer(reply, 0x9999))
        nx = struct.pack(">HHHHHH", 7, 0x8183, 1, 0, 0, 0) + q[12:]
        self.assertEqual(dnsguard.parse_answer(nx, 7), ("NXDOMAIN", []))


class Lookup(unittest.TestCase):
    def test_against_a_udp_server(self):
        # The Pi's runner may not send to 127.0.0.1 (its firewall refuses loopback), so the
        # "server" is the far end of a datagram socketpair: lookup still builds the query, sends
        # it, and parses the real reply bytes; only the address it sends to is recorded.
        mine, srv = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(srv.close)
        sent_to = []

        class Sock:
            def __init__(self, fam, kind):
                self.fam = fam
            def __enter__(self): return self
            def __exit__(self, *a): mine.close()
            def settimeout(self, t): mine.settimeout(t)
            def sendto(self, data, addr):
                sent_to.append((self.fam, addr))
                mine.send(data)
            def recv(self, n): return mine.recv(n)

        def answer():
            data = srv.recv(512)
            reply = (data[:2] + struct.pack(">HHHHH", 0x8180, 1, 1, 0, 0) + data[12:]
                     + b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 2, 4) + bytes([10, 0, 0, 7]))
            srv.send(reply)
        t = threading.Thread(target=answer, daemon=True)
        t.start()
        with patch.object(dnsguard.socket, "socket", Sock):
            r = dnsguard.lookup("pi.hole", "127.0.0.1:5353", timeout=2)
        t.join(2)
        self.assertEqual(r, {"ok": True, "rcode": "NOERROR", "addrs": ["10.0.0.7"], "error": ""})
        self.assertEqual(sent_to, [(socket.AF_INET, ("127.0.0.1", 5353))])


class Problems(unittest.TestCase):
    def test_all_fine(self):
        self.assertEqual(_keys(_st()), [])

    def test_nothing_answers_is_down(self):
        self.assertEqual(_keys(_st(local=SILENT, outside=SILENT)), ["down"])

    def test_only_outside_failing_is_upstream(self):
        probs = dnsguard.problems(_st(outside=NX), NOW, 14)
        self.assertEqual([p["key"] for p in probs], ["upstream"])
        self.assertIn("internet's DNS", probs[0]["text"])

    def test_only_pi_hole_failing_is_local(self):
        self.assertEqual(_keys(_st(local=NX)), ["local"])

    def test_blocking_off(self):
        self.assertEqual(_keys(_st(blocking=False)), ["blocking"])
        self.assertEqual(_keys(_st(blocking=None)), [])       # couldn't read: not an alert

    def test_stale_gravity(self):
        self.assertEqual(_keys(_st(updated=NOW - 15 * DAY)), ["gravity"])
        self.assertEqual(_keys(_st(updated=NOW - 13 * DAY)), [])
        self.assertEqual(_keys(_st(updated=None)), [])

    def test_empty_blocklists(self):
        st = _st(); st["gravity"]["count"] = 0
        self.assertEqual(_keys(st), ["empty"])
        st["gravity"]["count"] = None             # couldn't read: no claim
        self.assertEqual(_keys(st), [])

    def test_stopped_or_missing_container_is_not_ours(self):
        self.assertEqual(_keys(_st(container="stopped", local=SILENT, outside=SILENT)), [])
        self.assertEqual(_keys(_st(container="missing", local=None, outside=None)), [])

    def test_alert_text_says_what_to_try(self):
        text = dnsguard.alert_text(dnsguard.problems(_st(local=SILENT, outside=SILENT), NOW, 14))
        self.assertIn("docker restart pihole", text)
        self.assertIn("docker logs pihole --tail 30", text)
        self.assertIn("router's DNS to automatic", text)
        self.assertNotIn("router", dnsguard.alert_text(dnsguard.problems(_st(blocking=False), NOW, 14)))


class Decide(unittest.TestCase):
    def run_checks(self, sts):
        state, actions = {}, []
        for st in sts:
            actions.append(dnsguard.decide(state, st, dnsguard.problems(st, NOW, 14), NOW))
        return actions

    def test_alert_after_two_bad_checks(self):
        self.assertEqual(self.run_checks([_st(blocking=False), _st(blocking=False)]), [None, "alert"])

    def test_one_bad_check_then_fine_says_nothing(self):
        self.assertEqual(self.run_checks([_st(outside=NX), _st(), _st(outside=NX), _st()]),
                         [None, None, None, None])

    def test_one_alert_per_outage_then_back(self):
        bad = _st(local=SILENT, outside=SILENT)
        self.assertEqual(self.run_checks([bad, bad, bad, bad, _st(), _st()]),
                         [None, "alert", None, None, "back", None])

    def test_no_container_no_alert(self):
        gone = _st(container="missing", local=None, outside=None)
        self.assertEqual(self.run_checks([gone, gone, gone]), [None, None, None])

    def test_stopped_in_between_restarts_the_count(self):
        bad = _st(blocking=False)
        stopped = _st(container="stopped")
        self.assertEqual(self.run_checks([bad, stopped, bad, bad]), [None, None, None, "alert"])


class GuardJob(unittest.TestCase):
    def test_sends_one_alert_then_back_to_the_owner(self):
        state = {}
        sts = iter([_st(blocking=False)] * 3 + [_st()])
        bot = SimpleNamespace(send_message=AsyncMock())
        ctx = SimpleNamespace(bot=bot)
        with patch.object(dnsguard, "status", side_effect=lambda: next(sts)), \
                patch.object(dnsguard, "_load", side_effect=lambda: state), \
                patch.object(dnsguard, "_save"), \
                patch.object(dnsguard, "OWNER_ID", 77), \
                patch.object(dnsguard, "_alert_log", None), \
                patch.object(dnsguard.time, "time", return_value=NOW):
            for _ in range(4):
                asyncio.run(dnsguard.guard_job(ctx))
        texts = [c.args[1] for c in bot.send_message.call_args_list]
        self.assertEqual([c.args[0] for c in bot.send_message.call_args_list], [77, 77])
        self.assertIn("ad blocking is switched off", texts[0])
        self.assertIn("Pi-hole back", texts[1])


class Render(unittest.TestCase):
    def test_screens(self):
        self.assertIn("Pi-hole: working", dnsguard.render(_st(), NOW))
        bad = dnsguard.render(_st(outside=NX, blocking=False, updated=NOW - 20 * DAY), NOW)
        self.assertIn("needs attention", bad)
        self.assertIn("20 days ago", bad)
        self.assertIn("No <code>pihole</code> container", dnsguard.render(_st(container="missing"), NOW))


if __name__ == "__main__":
    unittest.main()
