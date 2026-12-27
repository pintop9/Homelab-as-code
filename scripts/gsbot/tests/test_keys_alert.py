"""keys_alert.py: expiry dates and sign-in checks become one Telegram message per new step, never a value."""
import datetime as dt
import email.message
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import features
import keys_alert
import keys_view

SECRET = "github_pat_" + "fake" * 8      # built here: no token-shaped text in the file
DAY = 86400


def _hdr(**kw):
    m = email.message.Message()
    for k, v in kw.items():
        m[k.replace("_", "-")] = v
    return m


def _now(y, mo, d):
    return dt.datetime(y, mo, d, 12, 0).timestamp()


class Probes(unittest.TestCase):
    def test_github_expiry_header(self):
        self.assertEqual(keys_alert.parse_gh_expiry("2027-01-15 12:00:00 UTC"), "2027-01-15")
        self.assertEqual(keys_alert.parse_gh_expiry("2027-01-15 12:00:00 +0000"), "2027-01-15")
        self.assertIsNone(keys_alert.parse_gh_expiry(None))
        self.assertIsNone(keys_alert.parse_gh_expiry("soon"))

    def test_github_ok_with_date_fails_and_unknown(self):
        h = _hdr(GitHub_Authentication_Token_Expiration="2027-01-15 12:00:00 UTC")
        with patch.object(keys_alert, "_get", return_value=(200, h)) as g:
            self.assertEqual(keys_alert.probe("github", SECRET), {"state": "ok", "expires": "2027-01-15"})
        self.assertEqual(g.call_args[0][0], "https://api.github.com/rate_limit")   # free, never rate limited
        with patch.object(keys_alert, "_get", return_value=(200, _hdr())):
            self.assertEqual(keys_alert.probe("github", SECRET), {"state": "ok", "expires": None})
        with patch.object(keys_alert, "_get", return_value=(401, _hdr())):
            self.assertEqual(keys_alert.probe("github", SECRET)["state"], "fails")
        with patch.object(keys_alert, "_get", return_value=(None, None)):
            self.assertEqual(keys_alert.probe("github", SECRET)["state"], "unknown")
        with patch.object(keys_alert, "_get", return_value=(503, _hdr())):
            self.assertEqual(keys_alert.probe("github", SECRET)["state"], "unknown")

    def test_other_services(self):
        with patch.object(keys_alert, "_get", return_value=(403, _hdr())):
            self.assertEqual(keys_alert.probe("anthropic", "k")["state"], "fails")
            self.assertEqual(keys_alert.probe("plex", "k")["state"], "unknown")   # only 401 counts there
        with patch.object(keys_alert, "_get", return_value=(401, _hdr())) as g:
            self.assertEqual(keys_alert.probe("tmdb", "a b&c")["state"], "fails")
        self.assertIn("api_key=a%20b%26c", g.call_args[0][0])
        with patch.object(keys_alert, "_get", return_value=(200, _hdr())) as g:
            keys_alert.probe("tmdb", "eyJhbGciOi.v4token")
        self.assertNotIn("api_key", g.call_args[0][0])
        self.assertEqual(keys_alert.probe("nothing", "k"), {"state": "unknown"})

    def test_get_never_returns_the_exception_text(self):
        with patch("urllib.request.urlopen", side_effect=OSError(f"boom {SECRET}")):
            self.assertEqual(keys_alert._get("https://x.invalid/?k=" + SECRET, {}), (None, None))


class Refresh(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.env = os.path.join(d, "x.env")
        self.write(SECRET)
        self.patches = [patch.object(keys_alert, "STATE", os.path.join(d, "a.json")),
                        patch.object(keys_view, "AUTO", os.path.join(d, "a.json")),
                        patch.object(keys_view, "STATE", os.path.join(d, "s.json")),
                        patch.object(keys_view, "LOCAL", os.path.join(d, "l.json"))]
        for p in self.patches:
            p.start()
        self.items = [{"id": "gh", "name": "GH", "host": "pi", "kind": "token", "probe": "github",
                       "where": {"env": {"file": self.env, "var": "GITHUB_TOKEN"}}},
                      {"id": "nope", "name": "N", "host": "pi", "kind": "token", "probe": "github",
                       "where": {"env": {"file": self.env, "var": "MISSING_TOKEN"}}}]

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def write(self, value):
        with open(self.env, "w") as fh:
            fh.write(f"GITHUB_TOKEN={value}\n")
        os.chmod(self.env, 0o600)

    def test_date_fails_unknown_and_a_new_key(self):
        seen = []

        def prober(kind, value):
            seen.append(value)
            return answers.pop(0)
        answers = [{"state": "ok", "expires": "2027-01-15"}]
        auto = keys_alert.refresh(self.items, now=1000, prober=prober)
        self.assertEqual(seen, [SECRET])                       # the missing key isn't checked
        self.assertEqual((auto["gh"]["expires"], auto["gh"]["source"]), ("2027-01-15", "GitHub"))
        answers = [{"state": "unknown"}]
        auto = keys_alert.refresh(self.items, now=2000, prober=prober)
        self.assertEqual(auto["gh"]["expires"], "2027-01-15")  # couldn't tell: keeps what it knew
        answers = [{"state": "fails", "code": 401}]
        auto = keys_alert.refresh(self.items, now=3000, prober=prober)
        self.assertIn("401", auto["gh"]["fails"])
        self.write("github_pat_NEWVALUE")
        answers = [{"state": "ok", "expires": None}]
        auto = keys_alert.refresh(self.items, now=4000, prober=prober)
        self.assertNotIn("fails", auto["gh"])
        self.assertNotIn("expires", auto["gh"])
        with open(keys_alert.STATE) as fh:
            raw = fh.read()
        self.assertNotIn(SECRET, raw)
        self.assertNotIn("NEWVALUE", raw)
        self.assertEqual(os.stat(keys_alert.STATE).st_mode & 0o777, 0o600)

    def test_a_key_taken_out_of_env_loses_what_was_found(self):
        answers = [{"state": "fails", "code": 401}]
        auto = keys_alert.refresh(self.items, now=1000, prober=lambda k, v: answers.pop(0))
        self.assertIn("fails", auto["gh"])
        st = {"salt": "ab" * 32, "seen": {}}
        self.write("")
        r = keys_view.check(self.items[0], st, {}, now=2000, auto=auto)   # before the next refresh
        self.assertNotIn("fails", r)
        auto = keys_alert.refresh(self.items, now=3000, prober=lambda k, v: self.fail("no value, no call"))
        self.assertNotIn("gh", auto)

    def test_probes_off_forgets_failures(self):
        answers = [{"state": "fails", "code": 401}]
        keys_alert.refresh(self.items, now=1000, prober=lambda k, v: answers.pop(0))
        keys_alert.forget_failures()
        self.assertNotIn("fails", keys_alert._load()["auto"]["gh"])

    def test_check_shows_found_date_and_failure(self):
        st = {"salt": "ab" * 32, "seen": {}}
        fp = keys_view.fingerprint(SECRET, st["salt"])
        auto = {"gh": {"expires": "2027-01-15", "source": "GitHub", "fp": fp}}
        r = keys_view.check(self.items[0], st, {}, now=_now(2027, 1, 10), auto=auto)
        self.assertEqual((r["expires"], r["expires_src"], r["level"]), ("2027-01-15", "GitHub", "warn"))
        auto["gh"]["fails"] = "its service answers HTTP 401"
        r = keys_view.check(self.items[0], st, {}, now=_now(2026, 6, 1), auto=auto)
        self.assertEqual(r["level"], "bad")
        auto["gh"]["fp"] = "00000000"                          # found for an older key: ignored
        r = keys_view.check(self.items[0], st, {}, now=_now(2026, 6, 1), auto=auto)
        self.assertNotIn("expires", r)
        self.assertNotIn("fails", r)

    def test_your_date_wins_until_the_key_changes(self):
        st = {"salt": "ab" * 32, "seen": {}}
        fp = keys_view.fingerprint(SECRET, st["salt"])
        auto = {"gh": {"expires": "2027-01-15", "source": "GitHub", "fp": fp}}
        local = {"gh": {"expires": "2026-12-20", "fp": fp}}
        r = keys_view.check(self.items[0], st, local, now=_now(2026, 12, 1), auto=auto)
        self.assertEqual((r["expires"], r["expires_src"]), ("2026-12-20", "you"))
        local["gh"]["fp"] = "ffffffff"
        r = keys_view.check(self.items[0], st, local, now=_now(2026, 12, 1), auto=auto)
        self.assertEqual(r["expires"], "2027-01-15")
        self.assertTrue(any("key changed" in f for f in r["facts"]))


class Messages(unittest.TestCase):
    E = {"id": "gh", "name": "GitHub token", "host": "pi", "where": {"env": {"file": "scripts/gsbot/.env", "var": "GITHUB_TOKEN"}}}
    F = {"id": "tm", "name": "TMDb", "host": "pi", "where": {"env": {"file": "scripts/gsbot/.env", "var": "TMDB_API_KEY"}}}
    DAYS = [14, 7, 3, 1]

    def run_at(self, now, rows, sent):
        return keys_alert.evaluate(rows, sent, now, self.DAYS, 3)

    def test_stages(self):
        today = dt.date(2026, 12, 18)
        self.assertEqual(keys_alert.stage_of({"expires": "2027-02-01"}, today, self.DAYS)[0], None)
        self.assertEqual(keys_alert.stage_of({"expires": "2027-01-01"}, today, self.DAYS)[0], "14")
        self.assertEqual(keys_alert.stage_of({"expires": "2026-12-25"}, today, self.DAYS)[0], "7")
        self.assertEqual(keys_alert.stage_of({"expires": "2026-12-19"}, today, self.DAYS)[0], "1")
        self.assertEqual(keys_alert.stage_of({"expires": "2026-12-18"}, today, self.DAYS)[0], "today")
        self.assertEqual(keys_alert.stage_of({"expires": "2026-12-01"}, today, self.DAYS)[0], "expired")
        self.assertEqual(keys_alert.stage_of({"fails": "x", "expires": "2030-01-01"}, today, self.DAYS)[0], "fails")

    def test_one_message_per_step_then_quiet(self):
        res = {"expires": "2027-01-01", "expires_src": "GitHub"}
        sent = {}
        text, sent = self.run_at(_now(2026, 12, 18), [(self.E, res)], sent)
        self.assertIn("expires in 14 days", text)
        self.assertIn("date from GitHub", text)
        self.assertIn("GITHUB_TOKEN in scripts/gsbot/.env", text)
        for day in (19, 20, 24):
            text, sent = self.run_at(_now(2026, 12, day), [(self.E, res)], sent)
            self.assertIsNone(text, day)
        text, sent = self.run_at(_now(2026, 12, 25), [(self.E, res)], sent)
        self.assertIn("in 7 days", text)
        text, sent = self.run_at(_now(2026, 12, 31), [(self.E, res)], sent)
        self.assertIn("tomorrow", text)
        text, sent = self.run_at(_now(2027, 1, 1), [(self.E, res)], sent)
        self.assertIn("expires today", text)
        text, sent = self.run_at(_now(2027, 1, 2), [(self.E, res)], sent)
        self.assertIn("expired on 2027-01-01", text)
        text, sent = self.run_at(_now(2027, 1, 3), [(self.E, res)], sent)
        self.assertIsNone(text)
        text, sent = self.run_at(_now(2027, 1, 5), [(self.E, res)], sent)
        self.assertIn("expired", text)                          # repeated after 3 days
        text, sent = self.run_at(_now(2027, 1, 6), [(self.E, {"level": "ok"})], sent)
        self.assertIn("fine again", text)
        self.assertEqual(sent, {})

    def test_a_key_taken_out_is_not_fine_again(self):
        sent = {"gh": {"stage": "fails", "for": "x", "ts": 0}}
        for level in ("off", "away", "bad"):
            text, new = self.run_at(_now(2027, 1, 6), [(self.E, {"level": level})], sent)
            self.assertIsNone(text, level)
            self.assertEqual(new, {})

    def test_bundled_worst_first_and_new_date_counts_again(self):
        rows = [(self.E, {"expires": "2026-12-25"}), (self.F, {"fails": "its service answers HTTP 401"})]
        text, sent = self.run_at(_now(2026, 12, 18), rows, {})
        self.assertEqual(text.count("🔑"), 1)
        self.assertLess(text.index("TMDb"), text.index("GitHub token"))
        rows[0] = (self.E, {"expires": "2026-12-24"})           # a different date = a new key's date
        text, sent = self.run_at(_now(2026, 12, 18), rows, sent)
        self.assertIn("GitHub token", text)
        self.assertNotIn("TMDb", text)

    def test_status_and_run_check_hold_no_value(self):
        st = {"auto": {}, "sent": {}}
        rows = [(self.E, {"expires": "2026-12-25", "level": "warn"})]
        with patch.object(keys_alert, "refresh"), \
             patch.object(keys_view, "_run_checks", return_value=(rows, {})), \
             patch.object(keys_alert, "_load", return_value=st), \
             patch.object(keys_alert, "_save"), \
             patch.object(keys_view, "env_value", return_value=SECRET):
            text, sent = keys_alert.run_check(now=_now(2026, 12, 18))
            text += keys_alert.status_text(now=_now(2026, 12, 18))
        self.assertNotIn(SECRET, text)
        self.assertIn("in 7 days", text)
        self.assertEqual(sent["gh"]["stage"], "7")


class Job(unittest.TestCase):
    """The step is remembered only once Telegram took the message."""

    def run_job(self, send_error=None):
        import asyncio
        from telegram.error import NetworkError
        marked = []

        class Bot:
            async def send_message(self, *a, **kw):
                if send_error:
                    raise NetworkError("down")

        class Ctx:
            bot = Bot()
        with patch.object(keys_alert, "run_check", return_value=("hi", {"gh": {"stage": "7"}})), \
             patch.object(keys_alert, "mark_sent", side_effect=marked.append), \
             patch.object(keys_alert, "_alert_log", None):
            asyncio.run(keys_alert.alert_job(Ctx()))
        return marked

    def test_marked_after_a_send(self):
        self.assertEqual(self.run_job(), [{"gh": {"stage": "7"}}])

    def test_not_marked_when_telegram_is_down(self):
        self.assertEqual(self.run_job(send_error=True), [])

    def test_zone_follows_dst(self):
        with patch.dict(os.environ, {"TZ": "Etc/UTC"}):
            z = keys_alert.local_zone()
        self.assertNotEqual(dt.datetime(2026, 1, 15, tzinfo=z).utcoffset(),
                            dt.datetime(2026, 7, 15, tzinfo=z).utcoffset())


class Wiring(unittest.TestCase):
    def test_feature_switch_and_inventory_probes(self):
        f = [x for x in features.FEATURES if x[0] == "keys_alert"]
        self.assertEqual(f[0][3], {"KEYS_ALERT": "off"})
        for e in keys_view.inventory():
            if e.get("probe"):
                self.assertIn(e["probe"], ("github", "anthropic", "plex", "tmdb"), e["id"])
                self.assertIn("env", e["where"], e["id"])

    def test_register_schedules_daily_and_at_start(self):
        calls = []

        class JQ:
            def run_daily(self, cb, time, name):
                calls.append(("daily", time.hour, name))

            def run_once(self, cb, when, name):
                calls.append(("once", when, name))

        class App:
            job_queue = JQ()
        with patch.object(keys_alert, "OWNER_ID", 1), patch.dict(os.environ, {"KEYS_ALERT_HOUR": "8"}):
            keys_alert.register(App())
        self.assertEqual(calls[0], ("daily", 8, "keys_alert"))
        calls.clear()
        with patch.object(keys_alert, "OWNER_ID", 1), patch.dict(os.environ, {"KEYS_ALERT": "off"}):
            keys_alert.register(App())
        self.assertEqual(calls, [])

    def test_settings(self):
        with patch.dict(os.environ, {"KEYS_ALERT_DAYS": "30, 5,x,0"}):
            self.assertEqual(keys_alert.warn_days(), [30, 5])
        with patch.dict(os.environ, {"KEYS_ALERT_DAYS": ""}):
            self.assertEqual(keys_alert.warn_days(), [14, 7, 3, 1])
        json.dumps(keys_alert.warn_days())


if __name__ == "__main__":
    unittest.main()
