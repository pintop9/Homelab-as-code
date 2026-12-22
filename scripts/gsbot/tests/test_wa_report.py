"""📲 wa_report.py: Pi checks for the WhatsApp bot, in WhatsApp's formatting."""
import io
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import downloads_view as dv
import wa_report as wr


def T(h, progress=0.3, state="downloading", **kw):
    return dict(hash=h * 40, name=f"Show {h}", state=state, progress=progress, added_on=ord(h), **kw)


class WhatsAppFormatTests(unittest.TestCase):
    def test_tags_become_whatsapp_marks(self):
        self.assertEqual(wr.to_whatsapp("<b>Uptime</b> <i>2 days</i> <code>0.5</code>"),
                         "*Uptime* _2 days_ `0.5`")

    def test_entities_unescaped_and_other_tags_dropped(self):
        self.assertEqual(wr.to_whatsapp('<a href="x">R&amp;D</a> &lt;3 <u>u</u>'), "R&D <3 u")

    def test_padded_text_keeps_marks_tight(self):
        # "* Memory *" isn't bold in WhatsApp
        self.assertEqual(wr.to_whatsapp("<b> Memory </b>x"), " *Memory* x".strip())
        self.assertEqual(wr.to_whatsapp("a<b>  </b>b"), "a  b")

    def test_pre_block(self):
        self.assertEqual(wr.to_whatsapp("<pre>a\nb</pre>"), "```a\nb```")


class StatusTests(unittest.TestCase):
    def test_status_uses_gsbot_snapshot(self):
        g = SimpleNamespace(_status_blocks=lambda: (["📡 <b>SYSTEM SNAPSHOT</b>", "", "🧠 <b>Memory</b> 40%"],
                                                     "🌡 <b>Temps</b> 🟢 cpu <code>48°C</code>"))
        self.assertEqual(wr.status_text(g),
                         "📡 *SYSTEM SNAPSHOT*\n\n🧠 *Memory* 40%\n\n🌡 *Temps* 🟢 cpu `48°C`")


class DownloadsTests(unittest.TestCase):
    def test_nothing_downloading(self):
        self.assertIn("Nothing downloading", wr.downloads_text(dv, []))

    def test_running_and_finished(self):
        items = [T("a", dlspeed=2 * 1024 * 1024, eta=600),
                 T("b", state="stalledDL", num_complete=1),
                 T("c", progress=1.0, state="uploading", completion_on=5),
                 T("d", _where="seedbox", eta=60)]
        text = wr.downloads_text(dv, items)
        self.assertIn("3 downloading", text)
        self.assertIn("*Show a*\n   30% · 2.0 MB/s · 10m 00s left", text)
        self.assertIn("*Show b*\n   30% · stalled (no peers)", text)
        self.assertIn("*Show d* (seedbox)", text)
        self.assertIn("✅ *Finished lately*\n• Show c", text)
        self.assertNotIn("<", text)

    def test_failed_ones_counted_not_listed(self):
        text = wr.downloads_text(dv, [T("a"), T("e", state="error")])
        self.assertIn("1 downloading", text)
        self.assertNotIn("Show e", text)
        self.assertIn("1 failed download(s)", text)

    def test_long_list_is_cut(self):
        items = [T(chr(ord("a") + i)) for i in range(wr.RUNNING_MAX + 2)]
        text = wr.downloads_text(dv, items)
        self.assertIn("2 older one(s) not shown", text)
        self.assertNotIn("*Show a*", text)

    def test_report_not_configured_and_error(self):
        off = SimpleNamespace(qbit_is_configured=lambda: False)
        self.assertIn("isn't set up", wr.downloads_report(dv, off))
        on = SimpleNamespace(qbit_is_configured=lambda: True)
        with patch.object(dv, "fetch_torrents", side_effect=RuntimeError("HTTP 403")):
            self.assertIn("Couldn't reach qBittorrent:_ HTTP 403", wr.downloads_report(dv, on))


class CliTests(unittest.TestCase):
    def test_unknown_check_refused(self):
        with patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(wr.main(["wa_report.py", "restart"]), 2)
        self.assertIn("usage", err.getvalue())

    def test_module_prints_stay_off_stdout(self):
        out = io.StringIO()
        fake = SimpleNamespace(_status_blocks=lambda: (print("loading noise") or ["<b>ok</b>"], ""))
        with patch("sys.stdout", out), patch("sys.stderr", io.StringIO()), \
                patch.dict("sys.modules", {"gsbot2": fake}):
            self.assertEqual(wr.main(["wa_report.py", "status"]), 0)
        self.assertEqual(out.getvalue(), "*ok*\n")


if __name__ == "__main__":
    unittest.main()
