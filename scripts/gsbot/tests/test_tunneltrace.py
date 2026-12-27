import asyncio
import os
import tempfile
import unittest
from unittest import mock

import tunneltrace as tt

SS = """0      0       192.168.1.3:45702 198.51.100.63:7844
\t cubic wscale:13,9 rto:264 rtt:61.708/0.461 mss:1388 bytes_retrans:2855 lastsnd:3496 lastrcv:3496 lastack:3436 retrans:0/3 minrtt:60.621
0      5120    192.168.1.3:55904 203.0.113.47:7844 timer:(on,12sec,4)
\t cubic wscale:13,9 rto:4224 backoff:4 rtt:5.1/0.4 mss:1388 lastsnd:900 lastrcv:41200 lastack:41200 retrans:1/9
"""


def conn(edge="203.0.113.47", backoff=0):
    return {"waiting": 0, "port": 1, "edge": edge, "backoff": backoff, "resending": 0, "resent": 0, "heard_ms": 100, "rtt_ms": 5.0}


class Connections(unittest.TestCase):
    def test_reads_the_kernels_list(self):
        a, b = tt.parse_ss(SS)
        self.assertEqual((a["edge"], a["resent"], a["backoff"], a["heard_ms"], a["rtt_ms"]), ("198.51.100.63", 3, 0, 3496, 61.708))
        self.assertEqual((b["waiting"], b["resending"], b["resent"], b["backoff"]), (5120, 1, 9, 4))
        self.assertEqual([tt.stuck(a), tt.stuck(b)], [False, True])
        self.assertEqual(tt.parse_ss(""), [])

    def test_when_it_records(self):
        ok, no = conn(), conn(backoff=3)
        self.assertFalse(tt.is_bad([ok] * 4, ["e"], 0))
        self.assertFalse(tt.is_bad([no, ok, ok, ok], ["e"], 0))       # one of four: cloudflared replaces it by itself
        self.assertTrue(tt.is_bad([no, no, ok, ok], ["e"], 0))
        self.assertTrue(tt.is_bad([no], ["e"], 0))
        self.assertFalse(tt.is_bad([], ["e"], tt.GONE_CHECKS - 1))        # a restart
        self.assertTrue(tt.is_bad([], ["e"], tt.GONE_CHECKS))
        self.assertFalse(tt.is_bad([], [], 99))                        # no tunnel on this machine
        self.assertFalse(tt.is_bad(None, ["e"], 99))                   # ss failed: says nothing

    def test_one_address_from_each_network_first(self):
        conns = [conn(e) for e in ("198.51.100.63", "198.51.100.73", "203.0.113.77", "203.0.113.47")]
        self.assertEqual({e.rsplit(".", 1)[0] for e in tt.pick_edges(conns)[:2]}, {"198.41.200", "198.41.192"})
        self.assertEqual(len(tt.pick_edges(conns)), 4)


class Path(unittest.TestCase):
    ON_WAY = "PING x\nFrom 192.168.1.1 icmp_seq=1 Time to live exceeded\nFrom 192.168.1.1 icmp_seq=2 Time to live exceeded\n"
    THERE = "64 bytes from 1.1.1.1: icmp_seq=1 ttl=59 time=4.12 ms\n64 bytes from 1.1.1.1: icmp_seq=2 ttl=59 time=5.0 ms\n"

    def test_a_step_on_the_way_and_the_end(self):
        s = tt.parse_ping(self.ON_WAY, 1)
        self.assertEqual((s["who"], s["answered"], s["reached"]), ("192.168.1.1", 2, False))
        s = tt.parse_ping(self.THERE, 6)
        self.assertEqual((s["who"], s["answered"], s["reached"], s["ms"]), ("1.1.1.1", 2, True, 5.0))
        self.assertEqual(tt.parse_ping("", 3)["answered"], 0)

    def steps(self, answers):
        with mock.patch.object(tt, "ping_step", lambda host, ttl: tt.parse_ping(answers.get(ttl, ""), ttl)):
            return tt.path("1.1.1.1")

    def test_stops_at_the_host(self):
        self.assertEqual([s["ttl"] for s in self.steps({1: self.ON_WAY, **{t: self.THERE for t in range(3, 11)}})], [1, 2, 3])

    def test_a_host_that_never_answers_shows_how_far_it_got(self):
        steps = self.steps({1: self.ON_WAY, 2: self.ON_WAY})
        self.assertEqual([s["ttl"] for s in steps], [1, 2])
        self.assertIn("NO ANSWER", tt.path_text("1.1.1.1", steps))
        self.assertIn("NO ANSWER", tt.path_text("1.1.1.1", []))


class Recording(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.join(tempfile.mkdtemp(), "trace")
        self.now = [conn(backoff=3)] * 4
        for name, new in (("TRACE_DIR", self.dir), ("TRACE_GAP", 0), ("TRACE_EVERY", 0), ("_last", -1e9), ("_edges", []), ("_gone", 0),
                          ("_LOCK", asyncio.Lock()), ("connections", lambda: self.now), ("path", lambda h: [])):
            p = mock.patch.object(tt, name, new)
            p.start()
            self.addCleanup(p.stop)

    def files(self):
        return os.listdir(self.dir) if os.path.isdir(self.dir) else []

    def test_records_the_bad_time_and_the_normal_picture_once(self):
        states = iter([[conn()] * 4, *[[conn(backoff=3)] * 4] * tt.TRACE_ROUNDS])
        with mock.patch.object(tt, "connections", lambda: next(states, [conn()] * 4)):
            asyncio.run(tt.watch_job(None))
            self.assertEqual(self.files(), [])          # well: nothing written
            asyncio.run(tt.watch_job(None))
        (f,) = self.files()
        text = open(os.path.join(self.dir, f)).read()
        self.assertEqual(text.count("== round"), tt.TRACE_ROUNDS)
        self.assertIn("STUCK", text)
        self.assertIn("well again", text)
        self.assertIn("to 203.0.113.47", text)
        self.assertIn("to 1.1.1.1", text)
        os.rename(os.path.join(self.dir, f), os.path.join(self.dir, "20200101-000000.txt"))
        asyncio.run(tt.watch_job(None))                 # bad again within QUIET
        self.assertEqual(len(self.files()), 1)

    def test_a_tunnel_that_stays_down_ends_the_recording(self):
        with mock.patch.object(tt, "WELL_WAIT", 0):
            asyncio.run(tt.watch_job(None))
        self.assertIn("still not well", open(os.path.join(self.dir, self.files()[0])).read())

    def test_a_planned_restart_is_not_an_incident(self):
        states = iter([[conn()] * 4, [], [], [conn()] * 4, [], [], [conn()] * 4])
        with mock.patch.object(tt, "connections", lambda: next(states)):
            for _ in range(7):
                asyncio.run(tt.watch_job(None))
        self.assertEqual(self.files(), [])

    def test_a_tunnel_switched_off_is_recorded_once(self):
        self.now = [conn()] * 4
        asyncio.run(tt.watch_job(None))
        self.now = []
        with mock.patch.object(tt, "WELL_WAIT", 0), mock.patch.object(tt, "QUIET", 0), \
                mock.patch.object(tt, "record", mock.AsyncMock(return_value="f")) as rec:
            for _ in range(tt.GONE_CHECKS * 5):
                asyncio.run(tt.watch_job(None))
            self.assertEqual(rec.await_count, 1)

    def test_a_full_disk_does_not_break_the_job(self):
        with mock.patch.object(tt, "_append", side_effect=OSError("disk full")):
            asyncio.run(tt.watch_job(None))

    def test_only_the_newest_are_kept(self):
        os.makedirs(self.dir)
        for i in range(tt.TRACE_KEEP + 4):
            open(os.path.join(self.dir, f"20260101-0000{i:02d}.txt"), "w").close()
        open(os.path.join(self.dir, "notes.txt"), "w").close()
        tt._tidy()
        self.assertEqual(len(self.files()), tt.TRACE_KEEP + 1)
        self.assertNotIn("20260101-000000.txt", self.files())


if __name__ == "__main__":
    unittest.main()
