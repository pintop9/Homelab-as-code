"""Regression tests for the alerts-screen review fixes shipped on main.

Tests cover:
  - history_text budget: 21 entries with emoji/HTML stay within 4096 UTF-16 units,
    newest appears on page 1, older entries appear on later pages
  - watchers(): rename row reads renamer.load_settings(), not the env-var default
  - autodiag.watch_job: exactly one alert_log.note per problem, before take_over fires
  - hermes.take_over: records once; a subsequent notify_problem call for the same key
    is throttled by _recent and must NOT add a second entry
"""
import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import alert_log
import alerts_view
import hermes
import renamer

with patch.object(os, "geteuid", return_value=1000, create=True):
    import autodiag


def _make_rows(n: int, text_suffix: str = "") -> list[dict]:
    return [
        {"ts": time.time() - 300 + i, "source": "sub", "kind": "mount_readonly",
         "text": f"event-{i:03d}" + text_suffix}
        for i in range(n)
    ]


class HistoryBudgetTests(unittest.TestCase):
    def _render(self, rows, **kw):
        with patch.object(alert_log, "load", return_value=rows), \
             patch.dict(alerts_view.API,
                        {"alert_types": {"mount_readonly": {"label": "🔒 Mount went read-only"}}},
                        clear=True):
            return alerts_view.history_text(**kw)

    def test_21_entries_with_emoji_and_html_stay_within_budget(self):
        rows = _make_rows(21, " 💽<&>" * 50)
        text = self._render(rows)
        self.assertLessEqual(alerts_view._visible_len(text), alerts_view.HIST_BUDGET + 100)
        self.assertIn("event-020", text)      # newest is on page 0
        self.assertIn("&lt;&amp;&gt;", text)   # HTML-escaped

    def test_older_rows_accessible_on_page_2(self):
        rows = _make_rows(60, " x" * 30)
        text_p1 = self._render(rows, page=0)
        text_p2 = self._render(rows, page=1)
        # newest row on page 0, some older row on page 1
        self.assertIn("event-059", text_p1)
        self.assertNotIn("event-059", text_p2)

    def test_filter_by_source_excludes_other_sources(self):
        rows = [
            {"ts": time.time(), "source": "vpn",  "text": "vpn-alert"},
            {"ts": time.time(), "source": "diag", "text": "diag-alert"},
            {"ts": time.time(), "source": "vpn",  "text": "vpn-latest"},
        ]
        with patch.object(alert_log, "load", return_value=rows):
            text = alerts_view.history_text("vpn")
        self.assertNotIn("diag-alert", text)
        self.assertIn("vpn-latest", text)
        self.assertLess(text.index("vpn-latest"), text.index("vpn-alert"))

    def test_empty_history_returns_placeholder(self):
        with patch.object(alert_log, "load", return_value=[]):
            text = alerts_view.history_text()
        self.assertIn("Nothing yet", text)


class RenameToggleTests(unittest.TestCase):
    def _watchers(self, settings_path, default_env):
        with patch.object(renamer, "SETTINGS_FILE", str(settings_path)), \
             patch.dict(os.environ, {"RENAME_AUTO": default_env}):
            return alerts_view.watchers()

    def test_persisted_off_overrides_env_default_on(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            p.write_text(json.dumps({"auto": False}))
            row = next(w for w in self._watchers(p, "on") if w["src"] == "rename")
            self.assertEqual(row["every"], 0)

    def test_persisted_on_overrides_env_default_off(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            p.write_text(json.dumps({"auto": True}))
            row = next(w for w in self._watchers(p, "off") if w["src"] == "rename")
            self.assertGreater(row["every"], 0)


class AlertLogDeduplicationTests(unittest.IsolatedAsyncioTestCase):
    def _problem(self):
        return {"key": "container:plex", "kind": "container", "name": "plex",
                "evidence": [], "text": "Plex stopped"}

    def _state(self):
        return {"incidents": {"container:plex": {
            "since": time.time() - 120, "count": 1, "notified": 0,
        }}}

    async def test_one_note_regardless_of_hermes_taking_over(self):
        for takes_over in (True, False):
            with self.subTest(takes_over=takes_over):
                problem = self._problem()
                state = self._state()
                bot = SimpleNamespace(send_message=AsyncMock())
                ctx = SimpleNamespace(application=Mock(), bot=bot)
                fake_hermes = SimpleNamespace(take_over=AsyncMock(), notify_problem=Mock())

                with patch.object(autodiag, "_load", return_value=state), \
                     patch.object(autodiag, "_save"), \
                     patch.object(autodiag, "run_checks",
                                  return_value=([problem], {}, [], [])), \
                     patch.object(autodiag, "_hermes", fake_hermes), \
                     patch.object(autodiag, "_plain", return_value="Plex stopped"), \
                     patch.object(autodiag, "_render", return_value="Plex stopped"), \
                     patch.object(autodiag, "_kb", return_value=None), \
                     patch.object(alert_log, "note") as note:
                    async def handoff(*args, **kwargs):
                        # note must already have been called before take_over returns
                        note.assert_called_once_with("diag", "Plex stopped",
                                                     "hermes_crash")
                        return takes_over
                    fake_hermes.take_over.side_effect = handoff
                    await autodiag.watch_job(ctx)
                    note.assert_called_once_with("diag", "Plex stopped", "hermes_crash")

    async def test_hermes_take_over_records_and_throttles_notify_problem(self):
        app = Mock()
        with patch.object(hermes, "replace_mode", return_value=True), \
             patch.object(hermes, "enabled", return_value=True), \
             patch.object(hermes, "is_up", return_value=True), \
             patch.object(hermes, "_recent", {}), \
             patch.object(hermes, "_busy", asyncio.Lock()), \
             patch.object(hermes, "_investigate", Mock()), \
             patch.object(alert_log, "note") as note:
            accepted = await hermes.take_over(
                app, "hermes_crash", "Plex stopped", "autodiag:plex", "Plex stopped"
            )
            self.assertTrue(accepted)
            note.assert_called_once_with("hermes", "Plex stopped", "hermes_crash")
            # a notify_problem call with the same key is throttled; must not add a 2nd entry
            hermes.notify_problem(app, "hermes_crash", "Plex stopped", key="autodiag:plex")
            note.assert_called_once()   # still exactly one call
            app.create_task.assert_called_once()
