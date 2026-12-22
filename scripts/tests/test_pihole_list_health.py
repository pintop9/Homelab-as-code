"""Tests for scripts/pihole_list_health.py (the weekly, read-only blocklist check).

Run: python3 -m unittest discover -s scripts/tests -v
The SQL runs against a small gravity.db built here with Pi-hole v6's tables (sqlite3 from Python
stands in for `docker exec pihole pihole-FTL sqlite3 -readonly`), so no Docker or network is needed.
"""
from __future__ import annotations

import argparse
import http.server
import importlib.util
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_ports import local_server  # noqa: E402

spec = importlib.util.spec_from_file_location("plh", ROOT / "scripts" / "pihole_list_health.py")
plh = importlib.util.module_from_spec(spec)
sys.modules["plh"] = plh
spec.loader.exec_module(plh)

NOW = 1_800_000_000
DAY = 86400

SCHEMA = """
CREATE TABLE adlist (id INTEGER PRIMARY KEY AUTOINCREMENT, address TEXT NOT NULL UNIQUE,
  enabled BOOLEAN NOT NULL DEFAULT 1, date_added INTEGER, date_modified INTEGER, comment TEXT,
  date_updated INTEGER, number INTEGER NOT NULL DEFAULT 0, invalid_domains INTEGER NOT NULL DEFAULT 0,
  status INTEGER NOT NULL DEFAULT 0, abp_entries INTEGER NOT NULL DEFAULT 0, type INTEGER NOT NULL DEFAULT 0);
CREATE TABLE gravity (domain TEXT NOT NULL, adlist_id INTEGER NOT NULL);
CREATE UNIQUE INDEX idx_gravity ON gravity (domain, adlist_id);
CREATE TABLE domainlist (id INTEGER PRIMARY KEY AUTOINCREMENT, type INTEGER NOT NULL DEFAULT 0,
  domain TEXT NOT NULL, enabled BOOLEAN NOT NULL DEFAULT 1, comment TEXT);
"""


class FakePihole:
    """Runs the script's queries on a local gravity.db, read-only, and records them."""

    def __init__(self, path: Path):
        self.path = path
        self.queries: list[str] = []

    def sql(self, query: str, timeout: int = 600) -> list[list[str]]:
        self.queries.append(query)
        con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        try:
            return [["" if v is None else str(v) for v in row] for row in con.execute(query)]
        finally:
            con.close()


def make_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    lists = [
        # id, address, enabled, comment, date_updated, number, status, type
        (1, "https://lists.example/hosts", 1, "", NOW - 2 * DAY, 4, 2, 0),
        (2, "https://cdn.example/gh/x/multi.txt", 1, "HaGeZi Multi NORMAL (config/pihole/adlists.txt)",
         NOW - 2 * DAY, 3, 2, 0),
        (3, "https://dead.example/list.txt", 1, "Dead list", NOW - 40 * DAY, 2, 3, 0),
        (4, "https://off.example/list.txt", 0, "Switched off", 0, 0, 0, 0),
        (5, "https://allow.example/list.txt", 1, "An allow list", NOW, 9, 2, 1),
    ]
    con.executemany("INSERT INTO adlist (id, address, enabled, comment, date_updated, number, status, type) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", lists)
    gravity = [
        ("ads.one.com", 1), ("ads.two.com", 1), ("tracker.three.com", 1), ("only-in-1.com", 1),
        ("||ads.one.com^", 2), ("||ads.two.com^", 2), ("||telegram.org^", 2),
        ("ads.one.com", 3), ("ads.two.com", 3),
    ]
    con.executemany("INSERT INTO gravity VALUES (?, ?)", gravity)
    con.executemany("INSERT INTO domainlist (type, domain, enabled) VALUES (?, ?, ?)", [
        (1, "plex.tv", 1),              # exact deny
        (0, "github.com", 1),           # exact allow
        (3, r"(^|\.)argotunnel\.com$", 1),   # regex deny
        (2, r"(^|\.)region2\.v2\.argotunnel\.com$", 1),  # regex allow saves region2
        (1, "ghcr.io", 0),              # disabled deny: ignored
    ])
    con.commit()
    con.close()


def args(**kw) -> argparse.Namespace:
    return argparse.Namespace(**({"no_net": False} | kw))


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "gravity.db"
        make_db(self.db)
        self.ph = FakePihole(self.db)
        self.nb = self.tmp / "never-block.txt"
        self.nb.write_text("# comment\nregion1.v2.argotunnel.com  tunnel\nregion2.v2.argotunnel.com\n"
                           "api.telegram.org   the bot\nplex.tv\ngithub.com\nghcr.io\ncloudflare-dns.com\n"
                           "not a domain\n")
        self._env = {k: v for k, v in plh.os.environ.items()}
        plh.os.environ["PIHOLE_NEVER_BLOCK_FILE"] = str(self.nb)
        plh.os.environ["PIHOLE_DNS"] = "127.0.0.1:53"

    def tearDown(self) -> None:
        plh.os.environ.clear()
        plh.os.environ.update(self._env)

    def run_check(self, probe=None, dns=None):
        probe = probe or (lambda url: ("404", 0) if "dead" in url else ("200", NOW - 3 * DAY))
        dns = dns or (lambda server, d: "blocked (0.0.0.0)" if d == "api.telegram.org" else "resolves")
        return plh.run(self.ph, args(), now=NOW, probe_fn=probe, dns_fn=dns)


class ReadOnlyTest(Base):
    def test_only_reads(self) -> None:
        self.run_check()
        self.assertTrue(self.ph.queries)
        for q in self.ph.queries:
            self.assertRegex(q.lstrip().upper(), r"^(SELECT|WITH)\b")
            self.assertNotRegex(q.upper(), r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE INTO|ATTACH|PRAGMA)\b")

    def test_real_command_is_readonly(self) -> None:
        src = (ROOT / "scripts" / "pihole_list_health.py").read_text()
        self.assertIn('"sqlite3", "-readonly"', src)
        self.assertNotIn("pihole -g", src)
        self.assertNotIn("/api/", src)       # never logs in to Pi-hole's API, which could write


class ListsTest(Base):
    def test_lists_graded(self) -> None:
        text, data, rc = self.run_check()
        by = {d["id"]: d for d in data["lists"]}
        self.assertNotIn(5, by)                     # allow lists are left out
        self.assertEqual(by[1]["level"], plh.OK)
        self.assertEqual(by[4]["level"], plh.OFF)
        dead = by[3]
        self.assertEqual(dead["level"], plh.BAD)
        notes = " ".join(dead["notes"])
        self.assertIn("HTTP 404", notes)
        self.assertIn("older copy", notes)
        self.assertIn("40d ago", notes)
        self.assertEqual(rc, 1)

    def test_overlap_counts_adblock_entries_as_plain_names(self) -> None:
        _, data, _ = self.run_check()
        by = {d["id"]: d for d in data["lists"]}
        self.assertEqual((by[1]["total"], by[1]["unique"]), (4, 2))
        self.assertEqual((by[2]["total"], by[2]["unique"]), (3, 1))
        # list 3 is 100% duplicated: both its domains are on list 1 and list 2
        self.assertEqual(by[3]["unique"], 0)
        self.assertIn("100% of it is on other lists", " ".join(by[3]["notes"]))
        self.assertEqual(by[3]["most_with_pct"], 100)

    def test_name_from_comment_or_address(self) -> None:
        _, data, _ = self.run_check()
        by = {d["id"]: d for d in data["lists"]}
        self.assertEqual(by[2]["name"], "HaGeZi Multi NORMAL")
        self.assertEqual(by[1]["name"], "lists.example/hosts")

    def test_unmaintained_upstream(self) -> None:
        _, data, _ = self.run_check(probe=lambda url: ("200", NOW - 400 * DAY))
        self.assertIn("maybe unmaintained", " ".join(data["lists"][0]["notes"]))

    def test_all_fine_exits_zero(self) -> None:
        con = sqlite3.connect(self.db)
        con.execute("DELETE FROM adlist WHERE id IN (2, 3)")
        con.execute("DELETE FROM gravity WHERE adlist_id IN (2, 3)")
        con.execute("DELETE FROM domainlist")
        con.commit(); con.close()
        text, _, rc = self.run_check(dns=lambda s, d: "resolves")
        self.assertEqual(rc, 0, text)
        self.assertIn("none of the 7 critical domains is blocked", text)
        self.assertTrue(text.startswith("✅"))


class NeverBlockTest(Base):
    def test_hits(self) -> None:
        text, data, _ = self.run_check()
        nb = {n["domain"]: n for n in data["never_block"]}
        self.assertNotIn("not", " ".join(nb))       # bad lines are skipped
        tg = nb["api.telegram.org"]                  # parent ||telegram.org^ on list 2, and live 0.0.0.0
        self.assertEqual(tg["level"], plh.BAD)
        self.assertEqual(tg["lists"], ["HaGeZi Multi NORMAL (||telegram.org^)"])
        self.assertEqual(nb["plex.tv"]["level"], plh.BAD)          # exact deny
        self.assertEqual(nb["region1.v2.argotunnel.com"]["level"], plh.BAD)   # regex deny
        self.assertEqual(nb["region2.v2.argotunnel.com"]["level"], plh.WARN)  # regex deny, regex allow saves it
        self.assertEqual(nb["ghcr.io"]["level"], plh.OK)           # disabled deny entry
        self.assertEqual(nb["github.com"]["level"], plh.OK)        # allowed, but on no list
        self.assertEqual(nb["cloudflare-dns.com"]["level"], plh.OK)
        self.assertIn("api.telegram.org (the bot): on HaGeZi Multi NORMAL (||telegram.org^)", text)
        self.assertIn("Pi-hole now: blocked (0.0.0.0)", text)

    def test_plain_hosts_parent_does_not_count(self) -> None:
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO gravity VALUES ('telegram.org', 1)")   # hosts style: only that exact name
        con.execute("DELETE FROM gravity WHERE domain = '||telegram.org^'")
        con.commit(); con.close()
        _, data, _ = self.run_check(dns=lambda s, d: "resolves")
        nb = {n["domain"]: n for n in data["never_block"]}
        self.assertEqual(nb["api.telegram.org"]["level"], plh.OK)

    def test_no_net_skips_probes_and_dns(self) -> None:
        def boom(*a):
            raise AssertionError("network used")
        _, data, _ = plh.run(self.ph, args(no_net=True), now=NOW, probe_fn=boom, dns_fn=boom)
        self.assertEqual(data["lists"][0]["http"], "")

    def test_shipped_file_parses(self) -> None:
        items = plh.read_never_block(ROOT / "config" / "pihole" / "never-block.txt")
        names = [d for d, _ in items]
        self.assertIn("region1.v2.argotunnel.com", names)
        self.assertIn("api.telegram.org", names)
        self.assertEqual(len(names), len(set(names)))
        self.assertGreaterEqual(len(names), 10)


class DnsTest(unittest.TestCase):
    def answer(self, qid: int, addrs: list[str], rcode: int = 0) -> bytes:
        msg = struct.pack(">HHHHHH", qid, 0x8180 | rcode, 1, len(addrs), 0, 0)
        msg += b"\x01a\x03com\x00" + struct.pack(">HH", 1, 1)
        for a in addrs:
            msg += b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + socket.inet_aton(a)
        return msg

    def test_parse(self) -> None:
        self.assertEqual(plh.read_a_answer(self.answer(7, ["0.0.0.0"]), 7), "blocked (0.0.0.0)")
        self.assertEqual(plh.read_a_answer(self.answer(7, ["104.16.1.1"]), 7), "resolves")
        self.assertEqual(plh.read_a_answer(self.answer(7, [], rcode=3), 7), "doesn't exist (NXDOMAIN)")
        self.assertEqual(plh.read_a_answer(self.answer(8, ["1.2.3.4"]), 7), "")      # wrong id
        self.assertEqual(plh.read_a_answer(b"\x00\x07", 7), "")


class ProbeTest(unittest.TestCase):
    def test_head_refused_falls_back_to_one_byte_get(self) -> None:
        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self):
                seen.append(("HEAD", self.path))
                self.send_response(405 if self.path == "/nohead" else (404 if self.path == "/gone" else 200))
                self.send_header("Last-Modified", "Wed, 01 Jan 2025 00:00:00 GMT")
                self.end_headers()

            def do_GET(self):
                seen.append(("GET", self.headers.get("Range")))
                self.send_response(206)
                self.send_header("Last-Modified", "Wed, 01 Jan 2025 00:00:00 GMT")
                self.end_headers()
                self.wfile.write(b"x")

            def log_message(self, *a):
                pass

        srv = local_server(http.server.ThreadingHTTPServer, H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            self.assertEqual(plh.probe(base + "/ok"), ("200", 1735689600))
            self.assertEqual(plh.probe(base + "/nohead"), ("206", 1735689600))
            self.assertIn(("GET", "bytes=0-0"), seen)
            self.assertEqual(plh.probe(base + "/gone"), ("404", 0))
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(plh.probe("file:///etc/pihole/local.list"), ("file", 0))


class InstallerTest(unittest.TestCase):
    def test_flagged_run_doesnt_leave_a_failed_unit(self) -> None:
        text = (ROOT / "scripts" / "install-pihole-list-health.sh").read_text()
        self.assertIn("SuccessExitStatus=1", text)   # exit 1 = "something to look at", not a failure
        self.assertIn("pihole_list_health.py --telegram", text)


if __name__ == "__main__":
    unittest.main()
