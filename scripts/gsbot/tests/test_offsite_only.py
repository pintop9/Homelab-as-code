"""Offsite box only: the Pi has no qBittorrent (QBIT_USER / QBIT_PASS not set) and the offsite box's login is
set. Everything works on the offsite box, and nothing calls, lists or names a qBittorrent on the Pi."""
import asyncio
import os
import tempfile
import unittest
from contextlib import ExitStack
from unittest import mock

import torrent2 as t
import downloads_view as dv

SB = {"hash": "d" * 40, "name": "Show.S01E01.1080p", "category": "sb-shows", "state": "downloading",
      "progress": 0.5, "size": 100, "dlspeed": 10, "upspeed": 0}
LOCAL_NAMES = ("Pi's qBittorrent", "Pi qBittorrent", "local qBittorrent")


def _pi_called(*a, **kw):
    raise AssertionError("the Pi's qBittorrent was called")


class OffsiteOnlyCase(unittest.TestCase):
    """offsite.env with a login, no QBIT_USER / QBIT_PASS, and a Pi client that fails the test if used."""
    pi_configured = False

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        env = os.path.join(self.dir, "offsite.env")
        with open(env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=https://u.s.offsite.example.com/qbittorrent\nOFFSITE_QBIT_USER=me\n"
                     "OFFSITE_QBIT_PASS=pw\n")
        self.offsite = mock.Mock()
        self.offsite.maindata.return_value = {"full_update": True, "rid": 1, "torrents": {SB["hash"]: dict(SB)}}
        self.stack = ExitStack()
        cred = "x" if self.pi_configured else ""
        for p in (mock.patch.object(t, "OFFSITE_ENV", env),
                  mock.patch.object(t, "OFFSITE_SYNC_STATE", os.path.join(self.dir, "none.json")),
                  mock.patch.object(t, "QBIT_USER", cred), mock.patch.object(t, "QBIT_PASS", cred),
                  mock.patch.object(t, "QBIT_OFFSITE", False), mock.patch.object(t, "DOWNLOADS_OFFSITE", True),
                  mock.patch.object(t, "_get_offsite_qbit", return_value=self.offsite)):
            self.stack.enter_context(p)
        if not self.pi_configured:
            self.stack.enter_context(mock.patch.object(t, "_get_qbit", side_effect=_pi_called))
        self._reset()

    def tearDown(self):
        self.stack.close()
        self._reset()

    def _reset(self):
        t._offsite_list.update(ts=0.0, items=[], error="")
        t._offsite_hashes.clear()
        t._offsite_sync.update(rid=0, torrents={})
        t._sync_state.update(mtime=None, synced={})
        t._pi_list["error"] = ""


class TheMode(OffsiteOnlyCase):
    def test_on_without_a_pi_qbittorrent(self):
        self.assertTrue(t.offsite_only())
        self.assertTrue(t.downloads_ready())

    def test_off_with_a_pi_qbittorrent(self):
        with mock.patch.object(t, "QBIT_USER", "admin"), mock.patch.object(t, "QBIT_PASS", "pw"):
            self.assertFalse(t.offsite_only())
            self.assertTrue(t.downloads_ready())
            self.assertFalse(t.offsite_adds_on())       # QBIT_OFFSITE still decides there

    def test_off_without_the_offsite_login(self):
        with mock.patch.object(t, "OFFSITE_ENV", os.path.join(self.dir, "missing.env")):
            self.assertFalse(t.offsite_only())
            self.assertFalse(t.downloads_ready())       # nothing to download with, as before


class Downloads(OffsiteOnlyCase):
    def test_adds_go_to_the_offsite_whatever_qbit_offsite_says(self):
        self.assertTrue(t.offsite_adds_on())
        added = []
        self.offsite.info.side_effect = lambda hashes: [dict(SB, hash=h) for h in hashes if added]
        self.offsite.downloads.return_value = []
        self.offsite.add.side_effect = lambda urls, **kw: added.append(kw) or {"state": "added"}
        res = t.qbit_add_verified({"magnet": "magnet:?xt=urn:btih:" + "a" * 40, "title": "x", "private": True},
                                  save_path=t.QBIT_SHOWS_PATH, verify_seconds=1)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["client"], "offsite")
        self.assertEqual(added[0]["category"], "sb-shows")

    def test_list_is_the_offsite_with_no_note(self):
        items = t.qbit_downloads_all()
        self.assertEqual([i["hash"] for i in items], [SB["hash"]])
        self.assertEqual(items[0]["_where"], "offsite")
        self.assertFalse(t.pi_qbit_down())
        head = dv._header("run", items, [], None)
        for name in LOCAL_NAMES:
            self.assertNotIn(name, head)

    def test_offsite_down_says_so_about_the_offsite(self):
        self.offsite.maindata.side_effect = RuntimeError("timed out")
        with self.assertRaises(t.QbitError) as e:
            t.qbit_downloads_all()
        self.assertIn("offsite", str(e.exception))
        text = dv._error_text(e.exception)
        for name in LOCAL_NAMES:
            self.assertNotIn(name, text)

    def test_plain_list_is_the_offsite_too(self):   # the stalled-download watch, /discover, ready-to-watch
        self.assertEqual([i["hash"] for i in t.qbit_downloads("")], [SB["hash"]])
        self.assertEqual(t.qbit_downloads("tg_bot"), [])

    def test_every_action_goes_to_the_offsite(self):
        qb = t.qbit_routed()
        self.assertTrue(t.on_offsite("f" * 40))             # also one the list hasn't caught up with
        qb._call("/api/v2/torrents/reannounce", {"hashes": "f" * 40})
        qb._call("/api/v2/torrents/createTags", {"tags": "x"})   # no torrent in it: still the offsite box's
        self.assertEqual(self.offsite._call.call_count, 2)
        with self.assertRaises(t.QbitError) as e:
            qb.set_location(["f" * 40], "/movies_downloads")
        self.assertEqual(str(e.exception), t.OFFSITE_NO_MOVE)

    def test_buttons_a_offsite_cant_use_are_gone(self):
        def labels(kb):
            return [b.text for row in kb.inline_keyboard for b in row]
        for kb in (dv.running_keyboard(False), dv.past_keyboard(0, 1)):
            self.assertNotIn("⚡ Speed control", labels(kb))
            self.assertNotIn("📂 Move", labels(kb))
        with mock.patch.object(t, "QBIT_USER", "admin"), mock.patch.object(t, "QBIT_PASS", "pw"):
            self.assertIn("⚡ Speed control", labels(dv.running_keyboard(False)))
            self.assertIn("📂 Move", labels(dv.running_keyboard(False)))
            self.assertIn("⚡ Speed control", labels(dv.past_keyboard(0, 1)))

    def test_static_view_and_whatsapp_report_work(self):
        import wa_report
        self.assertIn("Show.S01E01", dv.render_static())
        text = wa_report.downloads_report(dv, t)
        self.assertIn("(offsite box)", text)
        self.assertNotIn("isn't set up", text)

    def test_tracked_download_is_polled_on_the_offsite(self):
        self.offsite.info.return_value = [dict(SB)]
        self.assertEqual(t._poll_items([{"hash": SB["hash"], "client": "offsite"}, {"hash": "b" * 40}]),
                         [dict(SB), dict(SB)])


class BackgroundAndScreens(OffsiteOnlyCase):
    def test_vpn_guard_keeps_jackett_and_flaresolverr(self):
        import vpn
        with mock.patch.object(vpn, "DEPENDENTS", ["qbittorrent", "jackett", "flaresolverr"]), \
                mock.patch.object(vpn, "QBIT_CTR", "qbittorrent"):
            self.assertEqual(vpn._dependents(), ["jackett", "flaresolverr"])
            self.assertEqual(vpn._traffic(), "searches")
            with mock.patch.object(t, "QBIT_USER", "admin"), mock.patch.object(t, "QBIT_PASS", "pw"):
                self.assertEqual(vpn._dependents(), ["qbittorrent", "jackett", "flaresolverr"])
                self.assertEqual(vpn._traffic(), "downloads")

    def test_services_leave_it_out_without_naming_it(self):
        import availability
        with mock.patch.dict(os.environ, {"QBIT_URL": "http://127.0.0.1:8080", "CONTAINER_SCHEDULE": "off"}), \
                mock.patch.object(availability, "run_probe",
                                  side_effect=lambda p, _t: dict(p, state="up", detail="", ms=1)):
            ctrs = [{"name": "qbittorrent", "status": "Exited (0) 2 days ago", "host_id": "pi"},
                    {"name": "jackett", "status": "Up 2 days", "host_id": "pi"}]
            results, left_out = availability.check_all(ctrs)
            names = [r["name"] for r in results]
            self.assertNotIn("qbittorrent", names)
            self.assertNotIn("qBittorrent", names)
            self.assertIn("Offsite box qBittorrent", [p["name"] for p in availability.build_probes(
                set(), set(), {"OFFSITE_QBIT_URL": "https://u.box/qb"})])
            self.assertNotIn("qbittorrent", left_out)
            with mock.patch.object(t, "QBIT_USER", "admin"), mock.patch.object(t, "QBIT_PASS", "pw"):
                names = [r["name"] for r in availability.check_all(ctrs)[0]]
                self.assertIn("qbittorrent", names)
                self.assertIn("qBittorrent", names)

    def test_auto_diagnose_doesnt_expect_it(self):
        import autodiag
        c = {"Name": "/qbittorrent", "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}}}
        self.assertFalse(autodiag._expected(c))
        self.assertTrue(autodiag._expected(dict(c, Name="/jackett")))
        with mock.patch.object(t, "QBIT_USER", "admin"), mock.patch.object(t, "QBIT_PASS", "pw"):
            self.assertTrue(autodiag._expected(c))

    def test_plex_check_compares_plex_alone(self):
        import mediamounts
        with mock.patch.object(mediamounts, "CONTAINERS", ["plex", "qbittorrent"]), \
                mock.patch.object(mediamounts, "QBIT_CONTAINER", "qbittorrent"):
            self.assertEqual(mediamounts._containers(), ["plex"])
            with mock.patch.object(t, "QBIT_USER", "admin"), mock.patch.object(t, "QBIT_PASS", "pw"):
                self.assertEqual(mediamounts._containers(), ["plex", "qbittorrent"])

    def test_schedule_has_no_row_for_it(self):
        import scheduler
        with mock.patch.object(scheduler, "SCHEDULE", {"qbittorrent": [], "kometa": [(170, 420)]}), \
                mock.patch.dict(scheduler._state, {"enabled": True, "manual": [], "last": {}}):
            text, kb = scheduler._render()
            self.assertNotIn("qbittorrent", text)
            self.assertIn("kometa", text)
            self.assertNotIn("qbittorrent", " ".join(b.text for row in kb.inline_keyboard for b in row))
            self.assertTrue(scheduler.parked("qbittorrent"))    # still kept off
            with mock.patch.object(t, "QBIT_USER", "admin"), mock.patch.object(t, "QBIT_PASS", "pw"):
                self.assertIn("qbittorrent", scheduler._render()[0])

    def test_stream_guard_has_no_slow_mode(self):
        import streamguard as sg
        ctx = mock.Mock()
        with mock.patch.object(sg, "_streams", return_value=([], "")), \
                mock.patch.object(sg, "_measure_out"), \
                mock.patch.object(sg, "_watch_alerts", mock.AsyncMock()), \
                mock.patch.object(sg, "_boost_tick", mock.AsyncMock()), \
                mock.patch.object(sg, "_freeze_tick", mock.AsyncMock()), \
                mock.patch.object(sg, "_slow_mode_on", side_effect=_pi_called), \
                mock.patch.dict(sg._state, {"forced": True, "paused": False, "error": ""}):
            asyncio.run(sg._refresh(ctx))
            self.assertEqual(sg._state["error"], "")
            self.assertIsNone(sg._state["qbit_up_mbps"])
            text, kb = sg._render()
        self.assertNotIn("qBittorrent", text)
        self.assertNotIn("🐢 Slow now", [b.text for row in kb.inline_keyboard for b in row])

    def test_speed_test_uses_another_app_behind_the_vpn(self):
        import speedtest
        import vpn
        with mock.patch.object(vpn, "DEPENDENTS", ["qbittorrent", "jackett"]), \
                mock.patch.object(vpn, "QBIT_CTR", "qbittorrent"):
            self.assertEqual(speedtest._vpn_app(), "jackett")
        self.assertIsNone(speedtest.qbit_now())

    def test_stalled_download_watch_looks_at_the_offsite(self):
        import ai_torrents
        import scheduler
        seen = []
        with mock.patch.object(scheduler, "SCHEDULE", {"qbittorrent": []}), \
                mock.patch.dict(scheduler._state, {"enabled": True, "manual": []}), \
                mock.patch.object(ai_torrents, "_load", return_value={}), \
                mock.patch.object(ai_torrents, "_save"), \
                mock.patch.object(ai_torrents, "detect", side_effect=lambda tr, *a: seen.append(tr["hash"])):
            asyncio.run(ai_torrents.monitor_job(mock.MagicMock()))   # also with the old container parked
        self.assertEqual(seen, [SB["hash"]])

    def test_clean_up_treats_the_library_as_free_of_pi_torrents(self):
        import cleanup
        self.assertEqual(cleanup._pi_torrents(), [])
        with mock.patch.object(t, "OFFSITE_ENV", os.path.join(self.dir, "missing.env")):
            self.assertIsNone(cleanup._pi_torrents())       # not set up at all: left out, as before

    def test_broken_files_doesnt_name_it(self):
        import brokenfiles
        line = brokenfiles._line({"path": "/storage/shows/A/e1.mkv", "verdict": "outside"})
        self.assertNotIn("qBittorrent", line)

    def test_library_sort_and_rename_say_why_not(self):
        import library_sort
        import renamer
        ctx = mock.Mock(chat_data={})
        text, kb = asyncio.run(renamer.render_panel(ctx))
        self.assertEqual(text, renamer.OFFSITE_ONLY_TEXT)
        self.assertEqual(len(kb.inline_keyboard), 0)
        for msg in (text, library_sort.OFFSITE_ONLY_TEXT):
            self.assertIn("offsite", msg)
            self.assertNotIn("qBittorrent", msg)
        asyncio.run(library_sort._job(ctx))      # the job never asks the Pi's qBittorrent

    def test_menu_hides_what_cant_work_and_rewords_the_rest(self):
        import menu
        self.assertFalse(menu._shown("lsrt"))
        self.assertFalse(menu._shown("ren"))
        self.assertTrue(menu._shown("dls"))
        descs = {c.command: c.description for c in menu.bot_commands()}
        self.assertNotIn("librarysort", descs)
        self.assertNotIn("rename", descs)
        for d in descs.values():
            self.assertNotIn("qBittorrent", d)
            self.assertNotIn("Pi + offsite box", d)
        with mock.patch.object(t, "QBIT_USER", "admin"), mock.patch.object(t, "QBIT_PASS", "pw"):
            self.assertTrue(menu._shown("lsrt"))
            self.assertIn("qBittorrent", {c.command: c.description for c in menu.bot_commands()}["trtest"])

    def test_help_drops_and_rewords_its_lines(self):
        import gsbot2
        for old, _new in gsbot2.HELP_OFFSITE_ONLY:
            self.assertIn(old, gsbot2.HELP_TEXT, "HELP_TEXT changed: update HELP_OFFSITE_ONLY in gsbot2.py")
        text = gsbot2.help_text()
        for gone in ("qBittorrent", "Pi and offsite box", "/librarysort", "/rename", "slow down"):
            self.assertNotIn(gone, text)
        self.assertIn("/downloads — offsite box downloads", text)
        self.assertEqual("\n".join(gsbot2.help_chunks()), text)
        with mock.patch.object(t, "QBIT_USER", "admin"), mock.patch.object(t, "QBIT_PASS", "pw"):
            self.assertEqual(gsbot2.help_text(), gsbot2.HELP_TEXT)


class LocalInstallUnchanged(OffsiteOnlyCase):
    """With QBIT_USER / QBIT_PASS set, the Pi's qBittorrent is used as before."""
    pi_configured = True

    def test_pi_list_plus_the_offsite(self):
        pi = {"hash": "e" * 40, "name": "Local.Movie.2024", "category": "", "state": "uploading", "progress": 1.0}
        with mock.patch.object(t, "_get_qbit", return_value=mock.Mock(downloads=lambda category="": [dict(pi)])):
            self.assertEqual({i["hash"] for i in t.qbit_downloads_all()}, {pi["hash"], SB["hash"]})
            self.assertEqual([i["hash"] for i in t.qbit_downloads("")], [pi["hash"]])
            self.assertFalse(t.on_offsite(pi["hash"]))
            self.assertIs(t.qbit_routed().pi, t._get_qbit())

    def test_help_and_menu_as_before(self):
        import menu
        self.assertTrue(menu._shown("ren"))
        self.assertEqual({c.command: c.description for c in menu.bot_commands()}["downloads"],
                         "Pi + offsite box downloads, Sonarr/Radarr grabs")


if __name__ == "__main__":
    unittest.main()
