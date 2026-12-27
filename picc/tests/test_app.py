"""The screen itself, driven headless with demo data, plus LiveSource wired to a fake machine."""
import unittest

from picc.source import LiveSource, Result

try:
    from textual.widgets import DataTable, Input, OptionList, TabbedContent

    from picc.app import CommandCenter, ListPane
    from picc.demo import DemoSource
    HAVE_TEXTUAL = True
except ImportError:          # parser tests still run without Textual
    HAVE_TEXTUAL = False


class FakeRunner:
    """Answers LiveSource's commands from a table: first matching prefix wins."""
    label = "fake"

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def run(self, cmd, timeout=15):
        self.calls.append(cmd)
        for prefix, res in self.answers:
            if cmd.startswith(prefix) or prefix in cmd[:80]:
                return res
        return Result(0, "")


class LiveSourceWiring(unittest.TestCase):
    def test_docker_missing_is_explained_not_fatal(self):
        runner = FakeRunner([
            ("sudo -n true", Result(1, "")),
            ("docker ps", Result(1, "", "permission denied while trying to connect to the Docker daemon socket")),
            ("docker stats", Result(1, "")),
            ("systemctl list-units", Result(0, "gsbot.service loaded active running GS bot\n")),
            ("systemctl show '*.service'", Result(0, "Id=gsbot.service\nFragmentPath=/etc/systemd/system/gsbot.service\n")),
            ("systemctl list-timers", Result(0, "")),
            ("ss -tulpnH", Result(0, 'tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=611,fd=3))\n')),
            ("for p in 611", Result(0, "611 0::/system.slice/ssh.service \n")),
        ])
        snap = LiveSource(runner).snapshot()
        self.assertIn("docker group", snap.errors["containers"])
        self.assertEqual(snap.containers, [])
        self.assertEqual(snap.services[0].name, "gsbot")
        self.assertTrue(snap.services[0].custom)
        self.assertEqual(snap.listeners[0].owner, "ssh")
        # without passwordless sudo it must not keep asking sudo for ss
        self.assertNotIn("sudo -n ss -tulpnH", runner.calls)

    def test_ports_named_without_sudo(self):
        runner = FakeRunner([
            ("id -un", Result(0, "pi\n1000\n")),
            ("sudo -n true", Result(1, "")),
            ("ss -tulpnH", Result(0, "udp UNCONN 0 0 0.0.0.0:137 0.0.0.0:*\n"
                                     "udp UNCONN 0 0 172.17.0.1:137 0.0.0.0:*\n")),
            ("ps -eo uid=,pid=,comm=", Result(0, "0 1 systemd\n0 1007 nmbd\n##NET udp\n"
                                                 "  0: 00000000:0089 00000000:0000 07 0:0 0:0 0 0 0 1\n")),
            ("for p in 1007", Result(0, "1007 0::/system.slice/nmbd.service \n")),
        ])
        snap = LiveSource(runner).snapshot()
        self.assertEqual(len(snap.listeners), 1)
        l = snap.listeners[0]
        self.assertEqual((l.process, l.owner, l.guessed), ("nmbd", "nmbd", True))
        self.assertEqual(l.addresses, ["0.0.0.0", "172.17.0.1"])

    def test_owner_named_only_when_every_candidate_shares_it(self):
        runner = FakeRunner([
            ("id -un", Result(0, "pi\n1000\n")),
            ("sudo -n true", Result(1, "")),
            ("ss -tulpnH", Result(0, "tcp LISTEN 0 50 0.0.0.0:139 0.0.0.0:*\n"
                                     "tcp LISTEN 0 50 10.0.0.1:22 0.0.0.0:*\n"
                                     "tcp LISTEN 0 50 10.0.0.2:22 0.0.0.0:*\n")),
            ("ps -eo uid=,pid=,comm=", Result(0, "0 1022 smbd\n0 1041 smbd\n0 611 sshd\n0 700 sshd\n")),
            ("for p in", Result(0, "611 0::/system.slice/ssh.service \n700 0::/system.slice/ssh-lab.service \n"
                                   "1022 0::/system.slice/smbd.service \n1041 0::/system.slice/smbd.service \n")),
        ])
        snap = LiveSource(runner).snapshot()
        by_port = {l.port: l for l in snap.listeners}
        self.assertEqual((by_port[139].process, by_port[139].owner), ("smbd", "smbd"))
        self.assertEqual((by_port[22].process, by_port[22].owner), ("sshd", ""))   # two services: unknown

    def test_first_load_shows_tabs_as_they_arrive(self):
        import threading
        import time as _t
        gate = threading.Event()
        ps = '{"ID":"a1b2c3d4e5f6","Image":"pihole/pihole","Labels":"","Names":"pihole","Ports":"","State":"running","Status":"Up 1 hour"}\n'

        class SlowRunner(FakeRunner):
            def run(self, cmd, timeout=15, input=None):
                if cmd.startswith("systemctl show '*.service'"):
                    gate.wait(5)             # the slow read: everything else lands first
                if cmd.startswith("docker stats"):
                    _t.sleep(1.5)            # never waited on
                    return Result(0, '{"Name":"pihole","CPUPerc":"3.00%","MemUsage":"61MiB / 256MiB","MemPerc":"20%"}\n')
                return super().run(cmd, timeout)

        runner = SlowRunner([
            ("id -un", Result(0, "pi\n1000\n")),
            ("sudo -n true", Result(1, "")),
            ("docker ps", Result(0, ps)),
            ("systemctl list-units", Result(0, "gsbot.service loaded active running GS bot\n")),
            ("systemctl show '*.service'", Result(0, "Id=gsbot.service\nFragmentPath=/etc/systemd/system/gsbot.service\n")),
        ])
        src = LiveSource(runner)
        parts = []

        def on_partial(p):
            parts.append(p)
            if "services" in p.loading and "containers" not in p.loading:
                gate.set()

        start = _t.monotonic()
        snap = src.snapshot(on_partial=on_partial)
        self.assertLess(_t.monotonic() - start, 1.2)            # didn't wait for docker stats
        self.assertTrue(parts)
        self.assertIn("services", parts[0].loading)
        self.assertEqual(parts[-1].containers[0].name, "pihole")
        self.assertEqual(snap.loading, set())
        self.assertTrue(snap.services[0].custom)
        self.assertEqual(snap.containers[0].cpu, "")             # stats not in yet
        _t.sleep(1.8)
        again = []
        snap2 = src.snapshot(on_partial=again.append)
        self.assertEqual(again, [])                               # only the first load paints in parts
        self.assertEqual(snap2.containers[0].cpu, "3.00%")       # stats from the background read

    def test_slow_read_keeps_last_good_data(self):
        ps = '{"ID":"a1b2c3d4e5f6","Image":"pihole/pihole","Labels":"","Names":"pihole","Ports":"","State":"running","Status":"Up 1 hour"}\n'
        answers = [
            ("sudo -n true", Result(1, "")),
            ("docker ps", Result(0, ps)),
            ("systemctl list-units", Result(0, "gsbot.service loaded active running GS bot\n")),
        ]
        runner = FakeRunner(answers)
        src = LiveSource(runner, timeout=5)
        first = src.snapshot()
        self.assertEqual([c.name for c in first.containers], ["pihole"])
        self.assertNotIn("containers", first.errors)

        answers[1] = ("docker ps", Result(124, "", "timed out after 5s"))
        answers[2] = ("systemctl list-units", Result(124, "", "timed out after 5s"))
        second = src.snapshot()
        self.assertEqual([c.name for c in second.containers], ["pihole"])      # kept, not blanked
        self.assertIn("slow to answer", second.errors["containers"])
        self.assertEqual([s.name for s in second.services], ["gsbot"])
        self.assertIn("slow to answer", second.errors["services"])

    def test_slow_first_read_says_so(self):
        runner = FakeRunner([("sudo -n true", Result(1, "")),
                             ("docker ps", Result(124, "", "timed out after 5s"))])
        snap = LiveSource(runner, timeout=5).snapshot()
        self.assertIn("didn't answer in time", snap.errors["containers"])

    def test_no_systemd(self):
        bad = Result(1, "", "System has not been booted with systemd as init system (PID 1). Can't operate.")
        runner = FakeRunner([("sudo -n true", Result(1, "")), ("systemctl", bad)])
        snap = LiveSource(runner).snapshot()
        self.assertIn("systemd isn't running", snap.errors["services"])
        self.assertNotIn("jobs", snap.errors)      # one explanation is enough


@unittest.skipUnless(HAVE_TEXTUAL, "textual not installed")
class Screen(unittest.IsolatedAsyncioTestCase):
    async def test_tabs_search_and_jump(self):
        app = CommandCenter(DemoSource(seed=1), refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause(0.5)
            self.assertIsNotNone(app.snap)

            # Overview lists the demo's problems, worst first
            attention = app.query_one("#attention", OptionList)
            texts = [str(attention.get_option_at_index(i).prompt) for i in range(attention.option_count)]
            self.assertTrue(any("seedbox-sync" in t for t in texts))
            self.assertTrue(any("jellyfin" in t for t in texts))

            # number keys switch tabs
            await pilot.press("2")
            self.assertEqual(app.query_one(TabbedContent).active, "containers")
            table = app.query_one("#pane-containers", ListPane).table
            self.assertEqual(table.row_count, 12)

            # "/" searches the current tab
            await pilot.press("slash")
            for ch in "pihole":
                await pilot.press(ch)
            await pilot.pause(0.1)
            self.assertEqual(table.row_count, 1)
            await pilot.press("escape")
            await pilot.pause(0.1)
            self.assertEqual(app.query_one("#pane-containers", ListPane).query_one(Input).value, "")
            self.assertEqual(table.row_count, 12)

            # details pane fills in for the highlighted row
            await pilot.pause(0.8)
            details = str(app.query_one("#pane-containers .details").render())
            self.assertIn("last log lines", details)

            # services hide system ones until "a"
            await pilot.press("3")
            services = app.query_one("#pane-services", ListPane).table
            before = services.row_count
            await pilot.press("a")
            await pilot.pause(0.1)
            self.assertGreater(services.row_count, before)

    async def test_attention_jumps_to_the_row(self):
        app = CommandCenter(DemoSource(seed=1), refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause(0.5)
            attention = app.query_one("#attention", OptionList)
            idx = next(i for i in range(attention.option_count)
                       if "seedbox-sync" in str(attention.get_option_at_index(i).prompt))
            attention.focus()
            attention.highlighted = idx
            await pilot.press("enter")
            await pilot.pause(0.2)
            self.assertEqual(app.query_one(TabbedContent).active, "services")
            table = app.query_one("#pane-services", ListPane).table
            row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
            self.assertEqual(row_key.value, "seedbox-sync.service")

    async def test_help_opens_and_closes(self):
        app = CommandCenter(DemoSource(seed=1), refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.press("question_mark")
            self.assertEqual(type(app.screen).__name__, "HelpScreen")
            await pilot.press("escape")
            self.assertNotEqual(type(app.screen).__name__, "HelpScreen")


@unittest.skipUnless(HAVE_TEXTUAL, "textual not installed")
class Actions(unittest.IsolatedAsyncioTestCase):
    async def _containers(self, pilot, app, name):
        await pilot.pause(0.4)
        await pilot.press("2")
        pane = app.query_one("#pane-containers", ListPane)
        pane.select_key(name)
        await pilot.pause(0.2)
        return pane

    async def test_no_top_bar_and_tabs_not_repeated_at_the_bottom(self):
        from textual.widgets import Header
        app = CommandCenter(DemoSource(seed=1), refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause(0.3)
            self.assertEqual(len(app.query(Header)), 0)
            shown = {b.key for b in app.BINDINGS if b.show}
            self.assertFalse({"1", "2", "3", "4", "5"} & shown)
            self.assertFalse(app.ENABLE_COMMAND_PALETTE)
            # "Show all" only where it does something
            self.assertFalse(app.check_action("toggle_all", ()))
            await pilot.press("3")
            self.assertTrue(app.check_action("toggle_all", ()))

    async def test_critical_restart_asks_and_cancel_does_nothing(self):
        src = DemoSource(seed=1)
        app = CommandCenter(src, refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            await self._containers(pilot, app, "pihole")
            await pilot.press("enter")                  # actions menu
            await pilot.pause(0.2)
            self.assertEqual(type(app.screen).__name__, "ActionMenu")
            await pilot.press("enter")                  # Restart
            await pilot.pause(0.2)
            self.assertEqual(type(app.screen).__name__, "ConfirmScreen")
            self.assertIn("DNS", str(app.screen.query_one(".warning").render()))
            self.assertTrue(app.screen.query_one("#cancel").has_focus)   # safe default
            await pilot.press("enter")                  # = Cancel
            await pilot.pause(0.2)
            self.assertEqual(src.performed, [])

    async def test_confirmed_stop_runs_and_refreshes(self):
        src = DemoSource(seed=1)
        app = CommandCenter(src, refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            pane = await self._containers(pilot, app, "sonarr")
            await pilot.press("enter")
            await pilot.press("down", "enter")          # Stop
            await pilot.pause(0.2)
            await pilot.click("#ok")
            await pilot.pause(1.6)                      # action, then the refresh 1 s later
            self.assertEqual([(a.id, a.target) for a in src.performed], [("stop", "sonarr")])
            self.assertEqual(pane.objects["sonarr"].state, "exited")

    async def test_dangerous_needs_the_name_typed(self):
        src = DemoSource(seed=1)
        app = CommandCenter(src, refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause(0.4)
            await pilot.press("3")
            app.query_one("#pane-services", ListPane).select_key("docker.service")
            await pilot.pause(0.2)
            await pilot.press("enter")
            await pilot.press("down", "enter")          # Stop docker
            await pilot.pause(0.2)
            ok = app.screen.query_one("#ok")
            self.assertTrue(ok.disabled)
            for ch in "dock":
                await pilot.press(ch)
            self.assertTrue(ok.disabled)
            for ch in "er":
                await pilot.press(ch)
            await pilot.pause(0.1)
            self.assertFalse(ok.disabled)
            await pilot.press("escape")
            await pilot.pause(0.2)
            self.assertEqual(src.performed, [])

    async def test_read_only_menu_has_only_logs(self):
        app = CommandCenter(DemoSource(seed=1), refresh_s=60, read_only=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await self._containers(pilot, app, "sonarr")
            await pilot.press("enter")
            await pilot.pause(0.2)
            self.assertEqual([a.id for a in app.screen.actions], ["logs"])

    async def test_text_selection_is_enabled_in_tables_and_menus(self):
        from picc.actions import actions_for
        from picc.app import ActionMenu, SelectableOptionList
        from picc.model import Container

        app = CommandCenter(DemoSource(seed=1), refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause(0.4)
            await pilot.press("2")
            table = app.query_one("#pane-containers", ListPane).table
            self.assertTrue(table.allow_select)

            action = actions_for("container", Container("pihole", "image", "running", "Up"))[0]
            app.push_screen(ActionMenu("Container pihole", [action]))
            await pilot.pause(0.2)
            options = app.screen.query_one(SelectableOptionList)
            self.assertTrue(options.allow_select)
            self.assertTrue(app.screen.allow_select)

    async def test_live_logs_open_and_close(self):
        app = CommandCenter(DemoSource(seed=1), refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            await self._containers(pilot, app, "pihole")
            await pilot.press("l")
            await pilot.pause(1.2)
            self.assertEqual(type(app.screen).__name__, "LogScreen")
            from textual.widgets import RichLog
            self.assertGreater(len(app.screen.query_one(RichLog).lines), 0)
            await pilot.press("escape")
            await pilot.pause(0.2)
            self.assertNotEqual(type(app.screen).__name__, "LogScreen")

    async def test_live_logs_open_at_tail_and_scroll_up_pauses_follow(self):
        from picc.actions import Action
        from picc.app import LiveLog, LogScreen

        class Proc:
            def __init__(self):
                self.stdout = iter(f"line {i}\n" for i in range(500))

            def terminate(self):
                pass

        class Source(DemoSource):
            def follow(self, action):
                return Proc()

        source = Source(seed=1)
        app = CommandCenter(source, refresh_s=60)
        async with app.run_test(size=(100, 25)) as pilot:
            await pilot.pause(0.3)
            app.push_screen(LogScreen(source, Action("logs", "Live logs", "fake")))
            await pilot.pause(1.0)
            log = app.screen.query_one(LiveLog)
            # a busy machine is still writing lines after the pause: wait until all 500 are in
            for _ in range(50):
                if len(log.lines) >= 500:
                    break
                await pilot.pause(0.1)
            await pilot.pause(0.2)
            self.assertGreater(log.max_scroll_y, 0)
            self.assertGreaterEqual(log.scroll_y, log.max_scroll_y - 2)
            self.assertTrue(log.auto_scroll)

            await pilot.press("pageup")
            self.assertFalse(log.auto_scroll)
            self.assertLess(log.scroll_y, log.max_scroll_y)

            await pilot.press("space")
            self.assertTrue(log.auto_scroll)
            self.assertGreaterEqual(log.scroll_y, log.max_scroll_y - 2)

    async def test_typing_in_search_does_not_trigger_keys(self):
        app = CommandCenter(DemoSource(seed=1), refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            await self._containers(pilot, app, "pihole")
            await pilot.press("slash")
            for ch in "radarr":                         # contains r and a: refresh / show all keys
                await pilot.press(ch)
            pane = app.query_one("#pane-containers", ListPane)
            self.assertEqual(pane.query_one(Input).value, "radarr")
            self.assertEqual(type(app.screen).__name__, "Screen")

    async def test_quit_while_an_action_runs_asks_twice(self):
        app = CommandCenter(DemoSource(seed=1), refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause(0.3)
            app.busy.append("Restart pihole")
            await pilot.press("q")
            await pilot.pause(0.1)
            self.assertTrue(app.is_running)            # first q only warns
            await pilot.press("q")
            await pilot.pause(0.1)
        self.assertFalse(app.is_running)

    async def test_a_refresh_that_comes_due_while_closing_does_nothing(self):
        """An action sets a refresh for 1 s later. When picc closed in that second, it crashed
        ("No screens on stack"); on a busy Pi that also failed the Pi-hole tab's test."""
        app = CommandCenter(DemoSource(seed=1), refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
        self.assertEqual(app.screen_stack, [])
        app.action_refresh()

    async def test_go_to_a_hidden_or_filtered_owner(self):
        app = CommandCenter(DemoSource(seed=1), refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause(0.4)
            services = app.query_one("#pane-services", ListPane)
            self.assertNotIn("cups.service", services.objects)      # hidden by the default view
            services.query_one(Input).value = "docker"                # and a search that hides it too
            await pilot.pause(0.1)
            await pilot.press("5")
            app.query_one("#pane-listeners", ListPane).select_key("tcp:127.0.0.1:631")
            await pilot.pause(0.2)
            await pilot.press("enter", "enter")                       # Go to cups
            await pilot.pause(0.3)
            self.assertEqual(app.query_one(TabbedContent).active, "services")
            self.assertEqual(services.query_one(Input).value, "")
            row_key, _ = services.table.coordinate_to_cell_key(services.table.cursor_coordinate)
            self.assertEqual(row_key.value, "cups.service")

    async def test_closing_logs_while_they_start_kills_the_command(self):
        import threading

        class SlowProc:
            def __init__(self):
                self.killed = threading.Event()
                self.stdout = iter(())

            def terminate(self):
                self.killed.set()

        class SlowSource(DemoSource):
            def follow(self, a):
                self.proc = SlowProc()
                started.wait(2)              # the screen is closed before the command is up
                return self.proc

        started = threading.Event()
        src = SlowSource(seed=1)
        app = CommandCenter(src, refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            await self._containers(pilot, app, "pihole")
            await pilot.press("l")
            await pilot.pause(0.1)
            await pilot.press("escape")
            await pilot.pause(0.1)
            started.set()
            await pilot.pause(0.3)
            self.assertTrue(src.proc.killed.is_set())

    async def test_listener_goes_to_its_owner(self):
        app = CommandCenter(DemoSource(seed=1), refresh_s=60)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause(0.4)
            await pilot.press("5")
            app.query_one("#pane-listeners", ListPane).select_key("tcp:0.0.0.0:8053")
            await pilot.pause(0.2)
            await pilot.press("enter", "enter")
            await pilot.pause(0.3)
            self.assertEqual(app.query_one(TabbedContent).active, "containers")
            table = app.query_one("#pane-containers", ListPane).table
            row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
            self.assertEqual(row_key.value, "pihole")


if __name__ == "__main__":
    unittest.main()
