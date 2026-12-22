"""Pi-hole: parsing, the read-only allowlist, and the tab driven headless with demo data."""
import json
import unittest

from picc import actions as A
from picc.pihole import (AllowlistProtected, DemoPihole, DomainEntry, PiholeConfig, PiholeSource, api_call,
                         clean_domain, explain_search, looks_like_list, parse_state, recheck, split_output)
from picc.source import Result

try:
    from picc.app import CommandCenter, ListPane
    from picc.demo import DemoSource
    HAVE_TEXTUAL = True
except ImportError:
    HAVE_TEXTUAL = False

TUNNEL = {"region1.v2.argotunnel.com", "region2.v2.argotunnel.com"}


def allow_entries(st):
    return sorted((d.domain, d.kind, d.enabled, d.comment) for d in st.domains if d.allowed)


class AllowlistIsReadOnly(unittest.TestCase):
    def test_writes_to_the_allowlist_are_refused(self):
        bad = [
            ("POST", "/domains/allow/exact", {"domain": "x.com"}),
            ("PUT", "/domains/allow/exact/region1.v2.argotunnel.com", {"enabled": False}),
            ("DELETE", "/domains/allow/exact/region1.v2.argotunnel.com", None),
            ("DELETE", "/domains/allow/regex/x", None),
            ("POST", "/domains:batchDelete", [{"item": "x", "type": "allow", "kind": "exact"}]),
            ("POST", "/lists?type=allow", {"address": "https://x/y"}),
            ("DELETE", "/lists/https%3A%2F%2Fx?type=allow", None),
            ("POST", "/lists:batchDelete", None),
            ("POST", "/domains/exact", {"domain": "x.com"}),
            ("DELETE", "/domains/region1.v2.argotunnel.com", None),
            ("POST", "/config", {}),
            ("POST", "/action/flush/logs", None),
        ]
        for m, p, b in bad:
            with self.assertRaises(AllowlistProtected, msg=f"{m} {p}"):
                api_call(m, p, b if isinstance(b, dict) or b is None else None)

    def test_a_deny_write_cannot_move_an_allowed_domain(self):
        # PUT deny/... with type=allow would move an allow entry to the denylist (= remove it)
        with self.assertRaises(AllowlistProtected):
            api_call("PUT", "/domains/deny/exact/region1.v2.argotunnel.com", {"type": "allow", "kind": "exact"})
        with self.assertRaises(AllowlistProtected):
            api_call("PUT", "/lists/x?type=block", {"type": "allow"})
        with self.assertRaises(AllowlistProtected):
            recheck([("DELETE", "/domains/allow/exact/x", "")])

    def test_allowed_rows_have_no_actions(self):
        self.assertEqual(A.domain_actions(DomainEntry("region1.v2.argotunnel.com", "allow")), [])
        acts = A.domain_actions(DomainEntry("ads.example.net", "deny"))
        self.assertTrue(acts)
        for a in acts:
            for m, p, b in a.api:
                self.assertTrue(p.startswith("/domains/deny/"))
                self.assertIn(json.loads(b or "{}").get("type"), (None, "deny"))

    def test_allowlisted_host_is_not_a_blocklist(self):
        self.assertIn("allowlist", looks_like_list("http://region1.v2.argotunnel.com/x", TUNNEL))
        self.assertIn("website", looks_like_list("https://example.com", set()))
        self.assertIn("web address", looks_like_list("region1.v2.argotunnel.com", TUNNEL))
        self.assertEqual(looks_like_list("https://big.oisd.nl/domains", TUNNEL), "")


class ReviewFixes(unittest.TestCase):
    def test_pause_action_builds(self):
        a = A.blocking_action(True)
        self.assertEqual(a.risk, A.CRITICAL)
        self.assertIn("5 minutes", a.warning)
        self.assertEqual(A.blocking_action(False).id, "resume")

    def test_switched_off_allow_entry_does_not_count(self):
        from picc.pihole import PiholeState
        st = PiholeState(domains=[DomainEntry("a.com", "allow", enabled=False), DomainEntry("b.com", "allow")])
        self.assertEqual(st.allowed, {"b.com"})

    def test_partial_read_is_an_error(self):
        auth = json.dumps({"session": {"valid": True}})
        ok = json.dumps({"lists": []}) + "\nHTTP:200\n@@PICC@@\n"
        out = (auth + "\n@@PICC@@\n" + '{"error":{"message":"boom"}}\nHTTP:500\n@@PICC@@\n' + ok * 4)
        st = PiholeSource(FakeRunner(Result(0, out)), PiholeConfig()).snapshot()
        self.assertIn("stats", st.error)
        self.assertIn("boom", st.error)


class Parsing(unittest.TestCase):
    def test_split_and_parse(self):
        auth = json.dumps({"session": {"valid": True, "sid": "-"}})
        replies = [
            {"queries": {"total": 100, "blocked": 12, "percent_blocked": 12.0},
             "gravity": {"domains_being_blocked": 5000, "last_update": 1700000000}},
            {"blocking": "disabled", "timer": 120.5},
            {"lists": [{"address": "https://a/hosts", "type": "block", "enabled": True, "number": 10, "status": 4},
                       {"address": "https://b/allow", "type": "allow"}]},
            {"domains": [{"domain": "region1.v2.argotunnel.com", "type": "allow", "kind": "exact"},
                         {"domain": "ads.x", "type": "deny", "kind": "exact"}]},
            {"domains": [{"domain": "t.x", "count": 9}]},
        ]
        out = auth + "\n@@PICC@@\n" + "".join(json.dumps(r) + "\nHTTP:200\n@@PICC@@\n" for r in replies)
        a, rep = split_output(out)
        self.assertTrue(a["session"]["valid"])
        st = parse_state(rep)
        self.assertEqual((st.total, st.blocked, st.blocking, st.blocking_timer), (100, 12, "disabled", 120.5))
        self.assertEqual([l.address for l in st.lists], ["https://a/hosts"])   # allow lists aren't shown as blocklists
        self.assertEqual(st.lists[0].state, "download failed, no copy")
        self.assertEqual(st.allowed, {"region1.v2.argotunnel.com"})
        self.assertEqual(st.top[0].count, 9)

    def test_explain(self):
        txt = explain_search("ads.x", {"search": {"domains": [], "gravity": [{"address": "https://l", "type": "block"}]}})
        self.assertIn("On 1 blocklist", txt)
        self.assertIn("doesn't change the allowlist", txt)
        txt = explain_search("region1.v2.argotunnel.com", {"search": {"domains": [
            {"domain": "region1.v2.argotunnel.com", "type": "allow", "kind": "exact"}], "gravity": []}})
        self.assertIn("ALLOWED", txt)
        self.assertIn("isn't blocked", explain_search("ok.com", {"search": {}}))

    def test_clean_domain(self):
        self.assertEqual(clean_domain(" https://Ads.Example.com/x?y "), "ads.example.com")
        self.assertEqual(clean_domain("not a domain"), "")
        self.assertEqual(clean_domain("x; rm -rf /"), "")


class FakeRunner:
    label = "fake"

    def __init__(self, res):
        self.res, self.calls = res, []

    def run(self, cmd, timeout=15, input=None):
        self.calls.append(cmd)
        return self.res


class Live(unittest.TestCase):
    def test_command_runs_inside_the_container_and_quotes_everything(self):
        r = FakeRunner(Result(1, "", "Error response from daemon: No such container: pihole"))
        src = PiholeSource(r, PiholeConfig())
        st = src.snapshot()
        self.assertIn("isn't running", st.error)
        self.assertTrue(r.calls[0].startswith("docker exec pihole sh -c "))
        self.assertIn("GET /stats/summary ''", r.calls[0])

    def test_failed_write_is_reported(self):
        out = json.dumps({"session": {"valid": True}}) + "\n@@PICC@@\n" + json.dumps(
            {"error": {"key": "bad_request", "message": "Invalid request"}}) + "\nHTTP:400\n@@PICC@@\n"
        import picc.source as S
        import tempfile, pathlib
        old = S.LOG_FILE
        with tempfile.TemporaryDirectory() as d:
            S.LOG_FILE = pathlib.Path(d) / "a.log"
            try:
                res = PiholeSource(FakeRunner(Result(0, out)), PiholeConfig()).perform(
                    A.block_domain_action("ads.example.com").api)
            finally:
                S.LOG_FILE = old
        self.assertEqual(res.rc, 1)
        self.assertIn("Invalid request", res.err)
        with self.assertRaises(AllowlistProtected):
            PiholeSource(FakeRunner(Result(0, out)), PiholeConfig()).perform([("DELETE", "/domains/allow/exact/x", "")])


@unittest.skipUnless(HAVE_TEXTUAL, "textual not installed")
class Tab(unittest.IsolatedAsyncioTestCase):
    async def _open(self, pilot):
        await pilot.pause(0.5)
        await pilot.press("6")
        await pilot.pause(0.5)

    async def test_tab_shows_lists_and_keeps_allowlist(self):
        ph = DemoPihole()
        before = allow_entries(ph.state)
        app = CommandCenter(DemoSource(seed=1), refresh_s=60, pihole=ph)
        async with app.run_test(size=(140, 45)) as pilot:
            await self._open(pilot)
            self.assertEqual(app.tab, "pihole")
            lists = app.query_one("#pane-pihole-lists", ListPane)
            self.assertEqual(len(lists.items), 4)
            self.assertTrue(app.check_action("ph_block", ()))
            # the dead list shows up on the overview
            texts = [str(m) for _, _, m in app.attention_items(app.snap)]
            self.assertTrue(any("dead" in t or "old list" in t for t in texts), texts)
            # Enter on an allowed domain: no menu, nothing written
            await pilot.press("right_square_bracket")
            await pilot.pause(0.3)
            doms = app.query_one("#pane-pihole-domains", ListPane)
            self.assertTrue(doms.table.has_focus)
            doms.select_key("dom:allow:exact:region1.v2.argotunnel.com")
            await pilot.pause(0.2)
            await pilot.press("enter")
            await pilot.pause(0.2)
            self.assertNotEqual(type(app.screen).__name__, "ActionMenu")
        self.assertEqual(ph.calls, [])
        self.assertEqual(allow_entries(ph.state), before)

    async def test_block_add_and_toggle_never_touch_the_allowlist(self):
        ph = DemoPihole()
        before = allow_entries(ph.state)
        app = CommandCenter(DemoSource(seed=1), refresh_s=60, pihole=ph)
        async with app.run_test(size=(140, 45)) as pilot:
            await self._open(pilot)
            # block a domain on the allowlist: refused before any confirm
            await pilot.press("b")
            await pilot.pause(0.2)
            app.screen.query_one("#answer").value = "region1.v2.argotunnel.com"
            await pilot.press("enter")
            await pilot.pause(0.2)
            self.assertEqual(type(app.screen).__name__, "Screen")
            # block a normal one: confirm, run
            await pilot.press("b")
            await pilot.pause(0.2)
            app.screen.query_one("#answer").value = "https://Tracker.Example.org/x"
            await pilot.press("enter")
            await pilot.pause(0.2)
            self.assertEqual(type(app.screen).__name__, "ConfirmScreen")
            app.screen.query_one("#ok").press()
            await pilot.pause(0.8)
            # add a list
            await pilot.press("n")
            await pilot.pause(0.2)
            app.screen.query_one("#answer").value = "https://example.org/list.txt"
            await pilot.press("enter")
            await pilot.pause(0.2)
            app.screen.query_one("#ok").press()
            await pilot.pause(0.8)
            # switch the first list off via its menu
            lists = app.query_one("#pane-pihole-lists", ListPane)
            lists.table.focus()
            await pilot.press("enter")
            await pilot.pause(0.2)
            self.assertEqual(type(app.screen).__name__, "ActionMenu")
            await pilot.press("enter")
            await pilot.pause(0.2)
            app.screen.query_one("#ok").press()
            await pilot.pause(0.8)
        methods = [(m, p) for m, p, _ in ph.calls]
        self.assertIn(("POST", "/domains/deny/exact"), methods)
        self.assertIn(("POST", "/lists?type=block"), methods)
        self.assertTrue(any(m == "PUT" and p.startswith("/lists/") for m, p in methods))
        self.assertFalse([c for c in ph.calls if "allow" in c[1] or '"allow"' in c[2]])
        self.assertIn("tracker.example.org", {d.domain for d in ph.state.domains if d.type == "deny"})
        self.assertEqual(allow_entries(ph.state), before)

    async def test_last_good_lists_survive_repeated_failures(self):
        from picc.pihole import PiholeState
        app = CommandCenter(DemoSource(seed=1), refresh_s=60, pihole=DemoPihole())
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause(0.5)
            for _ in range(3):
                app._apply_pihole(PiholeState(error="down"))
            self.assertEqual(app.ph.error, "down")
            self.assertEqual(len(app.ph.lists), 4)
            self.assertEqual(len(app.query_one("#pane-pihole-lists", ListPane).items), 4)

    async def test_read_only_hides_changes_but_check_works(self):
        app = CommandCenter(DemoSource(seed=1), refresh_s=60, read_only=True, pihole=DemoPihole())
        async with app.run_test(size=(140, 45)) as pilot:
            await self._open(pilot)
            self.assertFalse(app.check_action("ph_block", ()))
            self.assertTrue(app.check_action("ph_check", ()))
            await pilot.press("c")
            await pilot.pause(0.2)
            app.screen.query_one("#answer").value = "ads.example.net"
            await pilot.press("enter")
            await pilot.pause(0.6)
            self.assertEqual(type(app.screen).__name__, "InfoScreen")


if __name__ == "__main__":
    unittest.main()
