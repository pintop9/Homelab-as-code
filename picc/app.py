"""Pi Command Center: one screen for the machine's health, containers, services, scheduled jobs
and open ports, with actions (start, stop, restart, logs, run now, pause) that always ask first."""
from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import time

from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.events import MouseScrollUp
from textual.screen import ModalScreen
from textual.widgets import (Button, DataTable, Footer, Input, OptionList, RichLog, Static, TabbedContent,
                             TabPane)
from textual.css.query import NoMatches
from textual.widgets.option_list import Option

from .actions import (CRITICAL, DANGEROUS, Action, actions_for, add_list_action, block_domain_action,
                      blocking_action, cleanup_actions, delete_many_action, gravity_action, question)
from .model import BAD, IDLE, OK, WARN, Container, Service, Snapshot, what_is
from .storage import BigItem, Drive, can_delete, human
from .pihole import AdList, DomainEntry, PiholeState, TopDomain, clean_domain, looks_like_list
from .source import KEY_SERVICES, action_error, needs_password

STYLE = {OK: "green", WARN: "yellow", BAD: "bold red", IDLE: "grey58"}
ICON = {OK: "●", WARN: "◐", BAD: "✖", IDLE: "○"}
TABS = ["overview", "containers", "services", "jobs", "listeners", "pihole", "storage"]
PIHOLE_PANES = ["pihole-lists", "pihole-domains", "pihole-top"]
STORAGE_PANES = ["storage-drives", "storage-browse", "storage-files", "storage-dirs"]
INNER = {"pihole": ("#ph-tabs", PIHOLE_PANES), "storage": ("#st-tabs", STORAGE_PANES)}
PIHOLE_KINDS = ("adlist", "domain", "topblocked")
READ_ONLY_ALLOW = ("Allowed domains are read-only in picc, so nothing here can undo what you allowed. "
                   "Change them in Pi-hole's admin page (Domains).")


# ── small formatting helpers ────────────────────────────────────────────────

def dot(level: str) -> Text:
    return Text(ICON[level], style=STYLE[level])


def coloured(s: str, level: str) -> Text:
    return Text(s, style=STYLE[level])


def bar(pct: float, warn: float = 80, bad: float = 90, width: int = 20) -> Text:
    pct = max(0.0, min(100.0, pct))
    n = round(pct / 100 * width)
    level = BAD if pct >= bad else WARN if pct >= warn else OK
    t = Text("█" * n, style=STYLE[level])
    t.append("░" * (width - n), style="grey35")
    t.append(f" {pct:4.0f}%", style=STYLE[level])
    return t


def human_kb(kb: float) -> str:
    for unit in ("KB", "MB", "GB", "TB"):
        if kb < 1024 or unit == "TB":
            return f"{kb:.0f} {unit}" if unit in ("KB", "MB") else f"{kb:.1f} {unit}"
        kb /= 1024
    return f"{kb:.1f} TB"


def human_duration(s: float) -> str:
    d, s = divmod(int(s), 86400)
    h, s = divmod(s, 3600)
    m = s // 60
    if d:
        return f"{d} day{'s' if d != 1 else ''}, {h} h"
    if h:
        return f"{h} h {m} min"
    return f"{m} min"


def ago(ts: float, now: float | None = None) -> str:
    if not ts:
        return "never"
    s = max(0.0, (now or time.time()) - ts)
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{s / 60:.0f} min ago"
    if s < 86400:
        return f"{s / 3600:.0f} h ago"
    d = int(s // 86400)
    return f"{d} day{'s' if d != 1 else ''} ago"


def short_url(url: str, width: int = 48) -> str:
    """https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts -> raw.githubusercontent.com/…/hosts"""
    rest = url.split("://", 1)[-1]
    if len(rest) <= width:
        return rest
    host, _, path = rest.partition("/")
    tail = path.rsplit("/", 1)[-1]
    out = f"{host}/…/{tail}"
    return out if len(out) <= width else out[:width - 1] + "…"


_HOSTPORT = re.compile(r":(\d+(?:-\d+)?)->")


def short_ports(ports: str) -> str:
    return ", ".join(dict.fromkeys(_HOSTPORT.findall(ports)))


def container_state(c: Container) -> str:
    if c.state == "running":
        return {"unhealthy": "running, but unhealthy", "starting": "starting up"}.get(c.health, "running")
    if c.state == "exited":
        m = re.match(r"Exited \((\d+)\)", c.status)
        code = m.group(1) if m else "?"
        return "finished OK" if code == "0" else f"stopped (error {code})"
    return {"restarting": "keeps restarting", "paused": "paused", "created": "created, never started",
            "dead": "dead"}.get(c.state, c.state)


def service_state(s: Service, timed: bool = False) -> str:
    """timed: a timer starts this service, so 'stopped' just means it's between runs."""
    if s.active == "active":
        return "running" if s.sub == "running" else "finished OK" if s.sub == "exited" else s.sub
    if s.active == "failed":
        return "failed"
    if s.active == "inactive":
        return "waiting for its timer" if timed else "stopped"
    return s.active


# ── one list tab: search box, table, details pane ───────────────────────────

class RowTable(DataTable):
    """A DataTable whose Enter is labelled at the bottom: it opens the row's actions."""
    BINDINGS = [Binding("enter", "select_cursor", "Actions")]
    ALLOW_SELECT = True


class SelectableOptionList(OptionList):
    ALLOW_SELECT = True


class BrowseTable(RowTable):
    """The folder browser's table: Enter opens a folder, Space selects, Backspace goes up."""
    BINDINGS = [Binding("enter", "select_cursor", "Open"),
                Binding("space", "app.br_mark", "Select"),
                Binding("backspace,left", "app.br_up", "Up"),
                Binding("right", "app.br_open", "Open folder", show=False),
                Binding("m", "app.br_menu", "Menu"),
                Binding("delete", "app.br_delete", "Delete selected")]


class ListPane(Vertical):
    """A filterable table plus a details pane for the highlighted row. Enter opens its actions."""

    BINDINGS = [Binding("l", "logs", "Logs")]

    def __init__(self, kind: str, columns: list[str], placeholder: str, **kw):
        super().__init__(**kw)
        self.kind = kind
        self.columns = columns
        self.placeholder = placeholder
        self.items: list[tuple[str, list, object]] = []
        self.objects: dict[str, object] = {}
        self._details_timer = None
        self._current_key: str | None = None

    def compose(self) -> ComposeResult:
        yield Static("", classes="note")
        yield Input(placeholder=self.placeholder, classes="search")
        yield (BrowseTable if self.kind == "entry" else RowTable)(cursor_type="row", zebra_stripes=True)
        with VerticalScroll(classes="details-box"):
            yield Static("Pick a row to see its details here.", classes="details")

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns(*self.columns)

    @property
    def table(self) -> DataTable:
        return self.query_one(DataTable)

    def check_action(self, action: str, parameters) -> bool | None:
        if action == "logs":
            return self.kind in ("container", "service", "job")
        return True

    def set_note(self, text: str, error: bool = False) -> None:
        """A line above the search box: an error (yellow) or a hint (grey)."""
        note = self.query_one(".note", Static)
        note.update(Text(text))
        note.set_class(error, "error")
        note.display = bool(text)

    def show(self, items: list[tuple[str, list, object]]) -> None:
        self.items = items
        self.objects = {k: o for k, _, o in items}
        self._rebuild()

    def _rebuild(self) -> None:
        t = self.table
        keep = self._current_key
        q = self.query_one(Input).value.strip().lower()
        t.clear()
        for key, cells, _ in self.items:
            if q and q not in " ".join(str(c) for c in cells).lower():
                continue
            t.add_row(*cells, key=key)
        if keep is not None:
            self.select_key(keep, quiet=True)

    def select_key(self, key: str, quiet: bool = False) -> bool:
        try:
            idx = self.table.get_row_index(key)
        except Exception:
            return False
        self.table.move_cursor(row=idx)
        if not quiet:
            self.table.focus()
            if key != self._current_key:
                # remember it now: a rebuild queued before the highlight event must keep this row
                self._current_key = key
                self._schedule_details()
        return True

    @property
    def current(self):
        return self.objects.get(self._current_key or "")

    def action_logs(self) -> None:
        if self.current is not None:
            self.app.open_logs(self.kind, self.current)

    @on(DataTable.RowSelected)
    def _selected(self, ev: DataTable.RowSelected) -> None:
        """Enter, or a click on the row that's already highlighted."""
        key = ev.row_key.value if ev.row_key else None
        obj = self.objects.get(key or "")
        if obj is not None:
            self._current_key = key
            self.app.open_actions(self.kind, obj)

    @on(Input.Changed)
    def _filter(self, _: Input.Changed) -> None:
        self._rebuild()

    @on(Input.Submitted)
    def _to_table(self, _: Input.Submitted) -> None:
        self.table.focus()

    @on(DataTable.RowHighlighted)
    def _highlighted(self, ev: DataTable.RowHighlighted) -> None:
        key = ev.row_key.value if ev.row_key else None
        if key == self._current_key and self._details_timer is None:
            return                      # same row after a refresh: keep the details as they are
        self._current_key = key
        self._schedule_details()

    def _schedule_details(self) -> None:
        if self._details_timer:
            self._details_timer.stop()
        # wait a moment so scrolling through rows doesn't fire a command per row
        self._details_timer = self.set_timer(0.35, self._load_details)

    def _load_details(self) -> None:
        self._details_timer = None
        obj = self.objects.get(self._current_key or "")
        if obj is not None:
            self.app.load_details(self.kind, obj, self.query_one(".details", Static))


# ── overview ────────────────────────────────────────────────────────────────

class AttentionList(SelectableOptionList):
    BINDINGS = [Binding("enter", "select", "Go to it")]


class Card(Static):
    def __init__(self, title: str, **kw):
        super().__init__("…", **kw)
        self.border_title = title


class HelpScreen(ModalScreen):
    BINDINGS = [Binding("escape,q,question_mark", "dismiss", "Close")]

    TEXT = """[b]Pi Command Center[/b]: everything running on this machine, on one screen.

[b]Moving around[/b]
  [b]1[/b]-[b]7[/b] or click   switch tab
  [b]↑ ↓[/b]          move through a list; details show at the bottom
  [b]Enter[/b]        what you can do with the row (or click it a second time)
  [b]Mouse drag[/b]   select text; [b]Ctrl+C[/b] copies it
  [b]l[/b]            live logs for the row
  [b]/[/b]            search the current list (Esc to stop searching)
  [b]a[/b]            show everything, including the system's own services and jobs
  [b]r[/b]            refresh now (it also refreshes on its own)
  [b]?[/b]            this help      [b]q[/b]  quit

[b]Actions always ask first[/b]
  Every action shows the exact command and waits for you. Cancel is the default.
  [yellow]⚠ Critical[/yellow] things (Pi-hole, Gluetun, the bot, Cloudflare tunnel…) also say what
  stops working while they're down.
  [bold red]Dangerous[/bold red] ones (stopping Docker, SSH or the network) make you type the name.
  Deleting a file shows its full path and asks you to type [b]confirm[/b].
  Everything picc runs is written to ~/.local/state/picc/actions.log.
  When sudo needs your password, picc steps aside and lets you type it.

[b]Colours[/b]
  [green]● green[/green]  working     [yellow]◐ yellow[/yellow]  starting, restarting or paused
  [bold red]✖ red[/bold red]    broken      [grey58]○ grey[/grey58]    stopped on purpose / not yours

[b]Tabs[/b]
  [b]Overview[/b]   health, and what needs your attention (Enter jumps to it)
  [b]Containers[/b] the Docker apps (Pi-hole, Plex, qBittorrent…)
  [b]Services[/b]   programs systemd runs (the bot, Docker, SSH…). Yours are marked.
  [b]Scheduled[/b]  jobs on a timer: systemd timers and cron. Run now, pause, resume.
  [b]Listeners[/b]  open ports, who owns them, and who can reach them
  [b]Pi-hole[/b]    blocklists, your blocked domains, what gets blocked most. [b]][/b] next list,
             [b]b[/b] block a domain, [b]c[/b] check why something is blocked, [b]n[/b] add a blocklist,
             [b]g[/b] update gravity, [b]p[/b] pause blocking for 5 minutes.
             Allowed domains are read-only here: picc never changes the allowlist.
  [b]Storage[/b]    every drive and mergerfs pool, drive health, [b]f[/b] biggest files, [b]d[/b] biggest
             folders, [b]x[/b] safe clean-ups. Enter on a drive browses it: Enter opens a folder,
             Backspace goes up, Space selects, [b]m[/b] menu, Del deletes what's selected (you type
             to confirm). Drives, pools, system files and app data are never offered.

Press Esc to close."""

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="help"):
            yield Static(self.TEXT)


class ActionMenu(ModalScreen):
    """What you can do with one row. Picking an entry returns its Action."""
    BINDINGS = [Binding("escape", "dismiss_none", "Close")]

    def __init__(self, title: str, actions: list[Action]):
        super().__init__()
        self.title_text = title
        self.actions = actions

    def compose(self) -> ComposeResult:
        with Vertical(id="menu", classes="dialog"):
            yield Static(Text(self.title_text, style="bold"), classes="dialog-title")
            options = []
            for i, a in enumerate(self.actions):
                t = Text(a.label, style="bold")
                if a.risk == DANGEROUS:
                    t.append("  ⚠ dangerous", style="bold red")
                elif a.risk == CRITICAL:
                    t.append("  ⚠", style="yellow")
                if a.hint:
                    t.append(f"\n{a.hint}", style="grey58")
                options.append(Option(t, id=str(i)))
            yield SelectableOptionList(*options, id="menu-list")
            yield Static(Text("Enter picks · Esc closes", style="grey58"))

    def on_mount(self) -> None:
        self.query_one("#menu-list").focus()

    @on(OptionList.OptionSelected, "#menu-list")
    def _pick(self, ev: OptionList.OptionSelected) -> None:
        self.dismiss(self.actions[int(ev.option.id or 0)])

    def action_dismiss_none(self) -> None:
        self.dismiss(None)


class ConfirmScreen(ModalScreen):
    """Ask before running an action. Cancel is focused; dangerous actions need typed confirmation."""
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, action: Action, shown_command: str):
        super().__init__()
        self.act = action
        self.shown_command = shown_command
        self.confirmation = action.confirmation if action.confirmation is not None else action.target

    def compose(self) -> ComposeResult:
        a = self.act
        with Vertical(id="confirm", classes="dialog " + a.risk):
            yield Static(Text(question(a), style="bold"), classes="dialog-title")
            if a.warning:
                warning = Static(Text(f"⚠ {a.warning}"), classes="warning")
                if a.id == "deletemany":
                    with VerticalScroll(id="delete-preview"):
                        yield warning
                else:
                    yield warning
            yield Static(Text.assemble(("Runs: ", "grey58"), (self.shown_command, "bold")), classes="command")
            if a.risk == DANGEROUS:
                prompt = (f"To confirm, type {self.confirmation} below."
                          if a.confirmation is not None
                          else f"To be sure, type {a.target} below.")
                yield Static(Text(prompt))
                yield Input(placeholder=self.confirmation, id="typed")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="cancel")
                label = a.label if a.risk == "normal" else f"{a.label} anyway"
                yield Button(label, id="ok", variant="error" if a.risk != "normal" else "primary",
                             disabled=a.risk == DANGEROUS)

    def on_mount(self) -> None:
        if self.act.risk == DANGEROUS:
            self.query_one("#typed", Input).focus()
        else:
            self.query_one("#cancel", Button).focus()

    @on(Input.Changed, "#typed")
    def _typed(self, ev: Input.Changed) -> None:
        self.query_one("#ok", Button).disabled = ev.value.strip() != self.confirmation

    @on(Input.Submitted, "#typed")
    def _typed_enter(self, ev: Input.Submitted) -> None:
        if ev.value.strip() == self.confirmation:
            self.dismiss(True)

    @on(Button.Pressed)
    def _pressed(self, ev: Button.Pressed) -> None:
        self.dismiss(ev.button.id == "ok")

    def action_cancel(self) -> None:
        self.dismiss(False)


class AskScreen(ModalScreen):
    """One question with a text box. Returns the text, or None on Esc."""
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, placeholder: str, hint: str = "", value: str = ""):
        super().__init__()
        self.title_text, self.placeholder, self.hint, self.value = title, placeholder, hint, value

    def compose(self) -> ComposeResult:
        with Vertical(id="ask", classes="dialog"):
            yield Static(Text(self.title_text, style="bold"), classes="dialog-title")
            if self.hint:
                yield Static(Text(self.hint, style="grey70"))
            yield Input(value=self.value, placeholder=self.placeholder, id="answer")
            yield Static(Text("Enter goes on · Esc cancels", style="grey58"))

    def on_mount(self) -> None:
        self.query_one("#answer", Input).focus()

    @on(Input.Submitted, "#answer")
    def _done(self, ev: Input.Submitted) -> None:
        self.dismiss(ev.value.strip() or None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class InfoScreen(ModalScreen):
    """A block of text (e.g. why a domain is blocked). Esc or Enter closes it."""
    BINDINGS = [Binding("escape,enter,q", "dismiss", "Close")]

    def __init__(self, title: str, body: str):
        super().__init__()
        self.title_text, self.body = title, body

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="info", classes="dialog"):
            yield Static(Text(self.title_text, style="bold"), classes="dialog-title")
            yield Static(Text(self.body), id="info-body")
            yield Static(Text("Esc closes", style="grey58"))


def _kill(proc) -> None:
    """End a log command and anything it started (it runs in its own process group)."""
    try:
        pid = getattr(proc, "pid", None)
        if pid:
            os.killpg(pid, signal.SIGTERM)
        else:
            proc.terminate()
    except (ProcessLookupError, PermissionError, OSError):
        pass


class LogScreen(ModalScreen):
    """Live output of `docker logs -f` / `journalctl -f`. Closing it stops the command."""
    BINDINGS = [Binding("escape,q", "close", "Close"),
                Binding("space", "toggle_follow", "Pause/Follow")]

    def __init__(self, source, action: Action, title: str = ""):
        super().__init__()
        self.source = source
        self.act = action
        self.title_text = title or f"Live logs: {action.target}"
        self.proc = None
        self.closed = False

    def compose(self) -> ComposeResult:
        with Vertical(id="logs"):
            yield Static(Text.assemble((self.title_text, "bold"),
                                       ("   Esc closes · scroll up pauses · Space follows latest", "grey58")),
                         id="logs-title")
            yield LiveLog(id="log", max_lines=5000, wrap=True, highlight=False, markup=False, auto_scroll=True)

    def on_mount(self) -> None:
        self.query_one(RichLog).focus()
        self._stream()

    @work(thread=True)
    def _stream(self) -> None:
        log = self.query_one(RichLog)
        try:
            proc = self.source.follow(self.act)
            self.proc = proc
            if self.closed:            # closed while the command was starting: don't leave it running
                self.proc = None
                _kill(proc)
                return
            for line in proc.stdout:
                if self.closed:
                    break
                self.app.call_from_thread(log.write, Text(line.rstrip("\n")))
        except Exception as e:  # show the problem in the window instead of crashing
            if not self.closed:
                self.app.call_from_thread(log.write, Text(f"Couldn't read the logs: {e}", style="red"))
            return
        if not self.closed:
            self.app.call_from_thread(log.write, Text("── the log command ended ──", style="grey58"))

    def action_toggle_follow(self) -> None:
        log = self.query_one(RichLog)
        log.auto_scroll = not log.auto_scroll
        if log.auto_scroll:
            log.scroll_end(animate=False)
        self.notify("Scrolling paused" if not log.auto_scroll else "Following new lines", timeout=1.5)

    def _stop(self) -> None:
        """End the log command. If it hasn't started yet, _stream kills it as soon as it does."""
        self.closed = True
        proc, self.proc = self.proc, None
        if proc is not None:
            _kill(proc)

    def on_unmount(self) -> None:
        self._stop()

    def action_close(self) -> None:
        self._stop()
        self.dismiss(None)


class LiveLog(RichLog):
    @on(MouseScrollUp)
    def _pause_follow_on_scroll(self, _: MouseScrollUp) -> None:
        self.auto_scroll = False

    def action_scroll_up(self) -> None:
        self.auto_scroll = False
        super().action_scroll_up()

    def action_page_up(self) -> None:
        self.auto_scroll = False
        super().action_page_up()


class DownScreen(ModalScreen):
    """The Pi doesn't answer: what was checked, what it means, what to do. Checks again every 10 s
    and gets out of the way by itself when the Pi is back."""
    BINDINGS = [Binding("r", "check", "Check now"), Binding("q", "quit_app", "Quit")]

    def __init__(self, remote, diagnosis):
        super().__init__()
        self.remote = remote
        self.diag = diagnosis
        self.checking = False

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="down", classes="dialog dangerous"):
            yield Static("", id="down-body")
            yield Static(Text("Checking again every 10 s · r checks now · q quits", style="grey58"), id="down-foot")

    def on_mount(self) -> None:
        self.show(self.diag)
        self.set_interval(10, self.action_check)

    def show(self, d) -> None:
        self.diag = d
        t = Text()
        t.append(f"Can't reach the Pi ({d.host})\n\n", style="bold")
        t.append(d.verdict + "\n\n", style="bold yellow")
        for c in d.checks:
            t.append("  ✔ " if c.ok else "  ✖ ", style="green" if c.ok else "bold red")
            t.append(f"{c.name}: ", style="bold")
            t.append(c.detail + "\n", style="grey70")
        if d.steps:
            t.append("\nWhat to do\n", style="bold")
            for i, step in enumerate(d.steps, 1):
                t.append(f"  {i}. {step}\n")
        t.append(f"\nLast checked {time.strftime('%H:%M:%S')}", style="grey58")
        self.query_one("#down-body", Static).update(t)

    def action_check(self) -> None:
        if self.checking:
            return
        self.checking = True

        def work_() -> None:
            from .remote import diagnose
            try:
                d = diagnose(self.remote)
            except Exception as e:
                d = self.diag
                d.verdict = f"Couldn't run the checks: {e}"
            self.app.call_from_thread(self._checked, d)
        self.run_worker(work_, thread=True, group="down-check", exclusive=True)

    def _checked(self, d) -> None:
        self.checking = False
        if d.ssh_ok:
            self.dismiss(True)
        else:
            self.show(d)

    def action_quit_app(self) -> None:
        self.app.exit()


class CommandCenter(App):
    TITLE = "Pi Command Center"
    ENABLE_COMMAND_PALETTE = False
    ALLOW_SELECT = True
    CSS = """
    Screen { background: $surface; }
    #ov-top { height: 7; grid-size: 4 1; grid-gutter: 0 1; }
    Card { border: round $primary; padding: 0 1; height: 100%; }
    #ov-mid { height: auto; max-height: 12; }
    #disks { height: auto; }
    #ov-bottom { height: 1fr; }
    #attention-box { width: 3fr; border: round $error; padding: 0 1; }
    #attention-box.good { border: round $success; }
    #attention { height: 1fr; border: none; background: transparent; }
    #glance { width: 2fr; height: 100%; }
    ListPane { height: 1fr; }
    ListPane .note { color: $text-muted; padding: 0 1; display: none; }
    ListPane .note.error { color: $warning; text-style: bold; }
    ListPane .search { margin: 0 0 0 0; }
    ListPane DataTable { height: 1fr; }
    ListPane .details-box { height: 12; border-top: solid $primary; padding: 0 1; }
    #help { width: 100; height: auto; max-height: 90%; border: thick $primary; background: $panel; padding: 1 2; }
    HelpScreen, ActionMenu, ConfirmScreen, AskScreen, InfoScreen, DownScreen { align: center middle; }
    #down { width: 96; height: auto; max-height: 95%; }
    #info { height: auto; max-height: 80%; }
    #ph-summary { height: auto; padding: 0 1; border: round $primary; }
    #ph-summary.warn { border: round $warning; }
    #ph-summary.bad { border: round $error; }
    #ph-tabs, #st-tabs { height: 1fr; }
    #ph-tabs ContentSwitcher, #st-tabs ContentSwitcher { height: 1fr; }
    #ph-tabs TabPane, #st-tabs TabPane { height: 1fr; padding: 0; }
    .dialog { width: 72; height: auto; max-height: 90%; border: thick $primary; background: $panel; padding: 1 2; }
    .dialog.critical { border: thick $warning; }
    .dialog.dangerous { border: thick $error; }
    .dialog-title { margin-bottom: 1; }
    #delete-preview { height: auto; max-height: 8; margin-bottom: 1; }
    #menu-list { height: auto; max-height: 20; border: none; background: transparent; margin-bottom: 1; }
    .warning { color: $warning; margin-bottom: 1; }
    .command { margin-bottom: 1; }
    .buttons { height: auto; align-horizontal: right; margin-top: 1; }
    .buttons Button { margin-left: 2; }
    #typed { margin-top: 1; }
    #logs { width: 100%; height: 100%; background: $surface; }
    #logs-title { padding: 0 1; background: $panel; }
    #log { height: 1fr; }
    """

    # 1-5 aren't shown at the bottom: the tabs at the top already say them
    BINDINGS = [
        Binding("1", "tab('overview')", "Overview", show=False),
        Binding("2", "tab('containers')", "Containers", show=False),
        Binding("3", "tab('services')", "Services", show=False),
        Binding("4", "tab('jobs')", "Scheduled", show=False),
        Binding("5", "tab('listeners')", "Listeners", show=False),
        Binding("6", "tab('pihole')", "Pi-hole", show=False),
        Binding("7", "tab('storage')", "Storage", show=False),
        Binding("f", "st_files", "Biggest files"),
        Binding("d", "st_dirs", "Biggest folders"),
        Binding("x", "st_clean", "Clean up"),
        Binding("b", "ph_block", "Block"),
        Binding("c", "ph_check", "Check"),
        Binding("n", "ph_addlist", "Add list"),
        Binding("g", "ph_gravity", "Gravity"),
        Binding("p", "ph_pause", "Pause"),
        Binding("right_square_bracket", "next_list", "Next list", show=False),
        Binding("slash", "search", "Search"),
        Binding("escape", "unsearch", "Stop search", show=False),
        Binding("a", "toggle_all", "Show all"),
        Binding("r", "refresh", "Refresh"),
        Binding("question_mark", "help", "Help"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, source, refresh_s: float = 5.0, read_only: bool = False, pihole=None, storage=None,
                 remote=None):
        super().__init__()
        self.source = source
        self.refresh_s = refresh_s
        self.read_only = read_only
        self.pihole = pihole            # PiholeSource / DemoPihole, or None when there's no Pi-hole
        self.ph: PiholeState | None = None
        self._ph_good: PiholeState | None = None     # last read without errors
        self._ph_loading = False
        self._ph_last = 0.0
        self.storage = storage          # StorageSource / DemoStorage, or None
        self.remote = remote            # SSHRunner when picc runs on the PC and drives the Pi
        self._st_last = 0.0
        self.scanning = ""
        self.browse_path = ""
        self.browse_items: list[BigItem] = []
        self.browse_sizes: dict[str, int] = {}
        self.marked: dict[str, BigItem] = {}
        self.drives: list[Drive] = []
        self.snap: Snapshot | None = None
        self.show_all = False
        self._loading = False
        self.busy: list[str] = []        # actions still running, e.g. "Restart pihole"
        self._quit_armed = False

    # layout

    def compose(self) -> ComposeResult:
        with TabbedContent(initial="overview", id="tabs"):
            with TabPane("1 Overview", id="overview"):
                with Grid(id="ov-top"):
                    yield Card("CPU", id="cpu")
                    yield Card("Memory", id="mem")
                    yield Card("Temperature", id="temp")
                    yield Card("Up time", id="uptime")
                with Vertical(id="ov-mid"):
                    yield Card("Disks", id="disks")
                with Horizontal(id="ov-bottom"):
                    with Vertical(id="attention-box"):
                        yield AttentionList(id="attention")
                    yield Card("At a glance", id="glance")
            with TabPane("2 Containers", id="containers"):
                yield ListPane("container", ["", "Name", "Group", "State", "CPU", "Memory", "Ports", "Image"],
                               "Search containers…  (e.g. pihole, media, stopped)", id="pane-containers")
            with TabPane("3 Services", id="services"):
                yield ListPane("service", ["", "Service", "State", "Yours?", "Description"],
                               "Search services…  (e.g. gsbot, failed, docker)", id="pane-services")
            with TabPane("4 Scheduled", id="jobs"):
                yield ListPane("job", ["", "Job", "Type", "When", "Next run", "Last run", "Runs"],
                               "Search scheduled jobs…  (e.g. update, cron, daily)", id="pane-jobs")
            with TabPane("5 Listeners", id="listeners"):
                yield ListPane("listener", ["", "Port", "Proto", "What it is", "Belongs to", "Who can reach it"],
                               "Search ports…  (e.g. 8053, plex, network)", id="pane-listeners")
            with TabPane("6 Pi-hole", id="pihole"):
                yield Static("Loading Pi-hole…", id="ph-summary")
                with TabbedContent(initial="pihole-lists", id="ph-tabs"):
                    with TabPane("Blocklists", id="pihole-lists"):
                        yield ListPane("adlist", ["", "List", "Domains", "Status", "Updated", "Comment"],
                                       "Search blocklists…  (e.g. oisd, failed, off)", id="pane-pihole-lists")
                    with TabPane("Your domains", id="pihole-domains"):
                        yield ListPane("domain", ["", "Domain", "List", "Match", "On?", "Comment"],
                                       "Search your domains…  (e.g. ads, allowed)", id="pane-pihole-domains")
                    with TabPane("Top blocked", id="pihole-top"):
                        yield ListPane("topblocked", ["", "Domain", "Blocked (24 h)"],
                                       "Search blocked domains…", id="pane-pihole-top")
            with TabPane("7 Storage", id="storage"):
                with TabbedContent(initial="storage-drives", id="st-tabs"):
                    with TabPane("Drives", id="storage-drives"):
                        yield ListPane("drive", ["", "Mounted at", "What", "Size", "Used", "Free", "Filesystem"],
                                       "Search drives…  (e.g. storage, usb, full)", id="pane-storage-drives")
                    with TabPane("Browse", id="storage-browse"):
                        yield ListPane("entry", ["", "Name", "Size", "Last changed"],
                                       "Search this folder…", id="pane-storage-browse")
                    with TabPane("Biggest files", id="storage-files"):
                        yield ListPane("bigfile", ["", "Size", "File", "Last changed"],
                                       "Search files…  (e.g. mkv, downloads, img)", id="pane-storage-files")
                    with TabPane("Biggest folders", id="storage-dirs"):
                        yield ListPane("bigdir", ["", "Size", "Folder"],
                                       "Search folders…", id="pane-storage-dirs")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#attention-box").border_title = "Needs attention"
        self.query_one("#ph-summary").border_title = "Pi-hole"
        self.action_refresh()
        self.set_interval(self.refresh_s, self.action_refresh)
        if self.pihole is None:
            self._render_pihole(None)       # once: there's nothing to refresh
        self.refresh_pihole()
        self.set_interval(5, self._pihole_tick)
        for pane, note in (("storage-files", "Pick a drive on Drives and press f to find its biggest files."),
                           ("storage-dirs", "Pick a drive on Drives and press d to see which folders take the space.")):
            self.query_one(f"#pane-{pane}", ListPane).set_note(note)

    @property
    def tab(self) -> str:
        try:
            return self.query_one("#tabs", TabbedContent).active
        except Exception:
            return "overview"

    # data

    @property
    def pi_down(self) -> bool:
        return isinstance(self.screen, DownScreen)

    def action_refresh(self) -> None:
        if not self.screen_stack or self.pi_down:   # no screen left: a refresh set before picc closed
            return
        if not self._loading:
            self._loading = True
            self._collect()
        if self.tab == "pihole":
            self.refresh_pihole()
        if self.tab == "storage":
            self.refresh_storage()

    def _pihole_tick(self) -> None:
        """Pi-hole is read every 15 s while its tab is open, otherwise once a minute (for the overview).
        Drives are read every 30 s while Storage is open."""
        if time.time() - self._ph_last >= (15 if self.tab == "pihole" else 60):
            self.refresh_pihole()
        if self.tab == "storage" and time.time() - self._st_last >= 30:
            self.refresh_storage()

    # Storage

    def refresh_storage(self) -> None:
        if self.storage is None:
            return
        self._st_last = time.time()

        def fetch() -> None:
            try:
                err, drives = self.storage.drives()
            except Exception as e:
                err, drives = f"Couldn't read the drives: {e}", []
            self.call_from_thread(self._render_drives, err, drives)
        self.run_worker(fetch, thread=True, group="storage", exclusive=True)

    def _render_drives(self, err: str, drives: list[Drive]) -> None:
        pane = self.query_one("#pane-storage-drives", ListPane)
        pane.set_note(err, error=True) if err else pane.set_note(
            "Enter: browse the drive · f: biggest files · d: biggest folders · x: clean up")
        if err and not drives:
            return
        self.drives = drives
        pane.show([(d.key, [dot(d.level), Text(d.mount, style="bold"), d.what, human(d.used + d.avail),
                            bar(d.percent, 80, 90, 10), human(d.avail), Text(d.fstype, style="grey70")], d)
                   for d in drives])

    # the folder browser

    def _mounts(self) -> list[str]:
        """Drives, pools and the folders pools are made of: never offered for deletion."""
        out = []
        for d in self.drives:
            out.append(d.mount)
            out += d.branches
        return out

    def open_dir(self, path: str, focus_name: str = "") -> None:
        if self.storage is None:
            return
        path = path.rstrip("/") or "/"
        pane = self.query_one("#pane-storage-browse", ListPane)
        if path != self.browse_path:
            pane.query_one(Input).value = ""
            pane._current_key = None
        self.browse_path = path
        pane.set_note(f"Opening {path}…")
        self.action_tab("storage-browse")

        def work_() -> None:
            try:
                err, items = self.storage.list_dir(path)
            except Exception as e:
                err, items = f"Couldn't open {path}: {e}", []
            self.call_from_thread(self._listed, path, err, items, focus_name)
            # measuring folders can take minutes on a big drive and can't be stopped half way, so
            # don't start it for a folder you only passed through
            time.sleep(0.6)
            if path != self.browse_path:
                return
            if not err:
                try:
                    sizes = self.storage.dir_sizes(path)
                except Exception:
                    sizes = {}
                self.call_from_thread(self._sized, path, sizes)
        self.run_worker(work_, thread=True, group="browse", exclusive=True)

    def _listed(self, path: str, err: str, items: list[BigItem], focus_name: str) -> None:
        if path != self.browse_path:
            return
        self.browse_items, self.browse_sizes = items, {}
        self._render_browse(err)
        pane = self.query_one("#pane-storage-browse", ListPane)
        key = "e:" + (f"{path.rstrip('/')}/{focus_name}" if focus_name else "..")
        if not pane.select_key(key):
            pane.table.focus()

    def _sized(self, path: str, sizes: dict[str, int]) -> None:
        if path != self.browse_path:
            return
        self.browse_sizes = sizes
        for i in self.browse_items:
            if i.is_dir and i.path in sizes:
                i.size = sizes[i.path]
        self.browse_items.sort(key=lambda b: (not b.is_dir, -b.size, b.name.lower()))
        self._render_browse()

    def _render_browse(self, err: str = "") -> None:
        pane = self.query_one("#pane-storage-browse", ListPane)
        path = self.browse_path
        sel = list(self.marked.values())
        if err:
            pane.set_note(err, error=True)
        else:
            sizing = "" if self.browse_sizes else " · measuring folders…"
            picked = (f" · {len(sel)} selected ({human(sum(i.size for i in sel))}): Del deletes them"
                      if sel else " · Space selects, Del deletes what's selected, m for the menu")
            pane.set_note(f"{path} · {len(self.browse_items)} items{sizing}{picked}")
        rows = []
        if path != "/":
            rows.append(("e:..", [Text("↰", style="grey58"), Text("..", style="bold"), "",
                                  Text("up one folder", style="grey58")],
                         BigItem(path.rsplit("/", 1)[0] or "/", 0, is_dir=True)))
        now = time.time()
        for i in self.browse_items:
            mark = (Text("✔", style="bold green") if i.path in self.marked
                    else Text("▸" if i.is_dir else " ", style="grey58"))
            size = human(i.size) if (not i.is_dir or i.path in self.browse_sizes) else "…"
            rows.append(("e:" + i.path, [mark, Text(i.name + ("/" if i.is_dir else ""),
                                                    style="bold" if i.is_dir else ""),
                                         size, ago(i.mtime, now)], i))
        pane.show(rows)

    def _browse_current(self) -> BigItem | None:
        pane = self.query_one("#pane-storage-browse", ListPane)
        if pane._current_key == "e:..":
            return None
        obj = pane.current
        return obj if isinstance(obj, BigItem) else None

    def action_br_up(self) -> None:
        if self.browse_path and self.browse_path != "/":
            parent, _, name = self.browse_path.rpartition("/")
            self.open_dir(parent or "/", focus_name=name)

    def action_br_open(self) -> None:
        pane = self.query_one("#pane-storage-browse", ListPane)
        cur = self._browse_current()
        if pane._current_key == "e:..":
            self.action_br_up()
        elif cur is not None and cur.is_dir:
            self.open_dir(cur.path)

    def action_br_mark(self) -> None:
        cur = self._browse_current()
        if cur is None or self.read_only:
            return
        if cur.path in self.marked:
            del self.marked[cur.path]
        else:
            self.marked[cur.path] = cur
        pane = self.query_one("#pane-storage-browse", ListPane)
        t = pane.table
        nxt = t.cursor_row + 1
        self._render_browse()
        if nxt < t.row_count:            # like a file manager: Space moves to the next row
            t.move_cursor(row=nxt)

    def action_br_menu(self) -> None:
        cur = self._browse_current()
        acts: list[Action] = []
        if cur is not None:
            if cur.is_dir:
                acts.append(Action("br-open", "Open", cur.path, hint="show what's inside"))
            if not self.read_only:
                on = cur.path in self.marked
                acts.append(Action("br-mark", "Unselect" if on else "Select", cur.path,
                                   hint="pick several, then delete them together"))
                if not can_delete(cur.path, self._mounts()):
                    acts.append(Action("br-del1", "Delete this " + ("folder" if cur.is_dir else "file"), cur.path,
                                       hint="can't be undone; full path shown, type confirm"))
            acts.append(Action("scanhere", "Biggest folders inside" if cur.is_dir else "Biggest folders here",
                               cur.path if cur.is_dir else self.browse_path, hint="scan for what takes the space"))
        if self.marked and not self.read_only:
            n = len(self.marked)
            acts.append(Action("br-delmany", f"Delete the {n} selected", f"{n} items",
                               hint=f"{human(sum(i.size for i in self.marked.values()))} · type confirm"))
            acts.append(Action("br-clear", "Clear the selection", "", hint=f"{n} selected now"))
        if not acts:
            return
        title = (cur.path if cur else self.browse_path) or "Browse"
        self.push_screen(ActionMenu(title, acts), self._br_picked)

    def _br_picked(self, a: Action | None) -> None:
        if a is None:
            return
        if a.id == "br-open":
            self.open_dir(a.target)
        elif a.id == "br-mark":
            self.action_br_mark()
        elif a.id == "br-del1":
            cur = self._browse_current()
            if cur is not None:
                self._delete_items([cur])
        elif a.id == "br-delmany":
            self.action_br_delete()
        elif a.id == "br-clear":
            self.marked.clear()
            self._render_browse()
        else:
            self._picked(a)

    def action_br_delete(self) -> None:
        if self.read_only:
            return
        items = list(self.marked.values())
        if not items:
            cur = self._browse_current()
            items = [cur] if cur is not None else []
        self._delete_items(items)

    def _delete_items(self, items: list[BigItem]) -> None:
        a = delete_many_action(items, self._mounts())
        if isinstance(a, str):
            self.notify(a, severity="warning", timeout=6)
            return
        self.push_screen(ConfirmScreen(a, a.command), lambda ok: self._run_action(a) if ok else None)

    def _scan_target(self) -> str:
        pane = self._active_pane()
        obj = pane.current if pane else None
        if isinstance(obj, Drive):
            return obj.mount
        if isinstance(obj, BigItem):
            return obj.path if obj.is_dir else obj.path.rsplit("/", 1)[0] or "/"
        drives = self.query_one("#pane-storage-drives", ListPane)
        cur = drives.current
        return cur.mount if isinstance(cur, Drive) else "/"

    def action_st_files(self) -> None:
        self._scan("files", self._scan_target())

    def action_st_dirs(self) -> None:
        self._scan("dirs", self._scan_target())

    def _scan(self, what: str, path: str) -> None:
        if self.scanning:
            self.notify(f"Still scanning {self.scanning}: one scan at a time.", timeout=3)
            return
        pane_id = "storage-files" if what == "files" else "storage-dirs"
        pane = self.query_one(f"#pane-{pane_id}", ListPane)
        self.scanning = path
        label = "files over 100 MB" if what == "files" else "folder sizes"
        pane.set_note(f"Scanning {path} for {label}… big drives take a few minutes (it runs gently, "
                      "so Plex and downloads don't slow down).")
        pane.show([])
        self.action_tab(pane_id)
        started = time.time()

        def work_() -> None:
            try:
                err, items = (self.storage.big_files if what == "files" else self.storage.big_dirs)(path)
            except Exception as e:
                err, items = f"The scan failed: {e}", []
            self.call_from_thread(self._scanned, what, path, err, items, time.time() - started)
        self.run_worker(work_, thread=True, group="scan")

    def _scanned(self, what: str, path: str, err: str, items: list[BigItem], took: float) -> None:
        self.scanning = ""
        pane = self.query_one("#pane-storage-files" if what == "files" else "#pane-storage-dirs", ListPane)
        if err:
            pane.set_note(err, error=True)
        else:
            total = sum(i.size for i in items)
            what_s = "files over 100 MB" if what == "files" else "biggest folders"
            pane.set_note(f"{path}: {len(items)} {what_s}"
                          + (f", {human(total)} together" if what == "files" and items else "")
                          + f" · scanned {time.strftime('%H:%M')} in {human_duration(took) if took >= 60 else f'{took:.0f} s'}"
                          + " · Enter: what you can do")
        now = time.time()
        if what == "files":
            pane.show([(i.key, [dot(WARN if i.size >= 20 * 1024 ** 3 else OK), Text(human(i.size), style="bold"),
                                i.path, ago(i.mtime, now)], i) for i in items])
        else:
            pane.show([(i.key, [dot(OK), Text(human(i.size), style="bold"), i.path], i) for i in items])

    def action_st_clean(self) -> None:
        def fetch() -> None:
            try:
                sizes = self.storage.cleanup_sizes()
            except Exception:
                sizes = {}
            self.call_from_thread(self.push_screen, ActionMenu("Clean up: safe ways to free space",
                                                               cleanup_actions(sizes)), self._picked)
        self.notify("Measuring what can be freed…", timeout=2)
        self.run_worker(fetch, thread=True, group="cleanup", exclusive=True)

    def refresh_pihole(self) -> None:
        if self.pihole is None or self._ph_loading:
            return
        self._ph_loading = True
        self._ph_last = time.time()

        def fetch() -> None:
            try:
                st = self.pihole.snapshot()
            except Exception as e:
                st = PiholeState(taken_at=time.time(), error=f"Couldn't read Pi-hole: {e}")
            self.call_from_thread(self._apply_pihole, st)
        self.run_worker(fetch, thread=True, group="pihole")

    def _apply_pihole(self, st: PiholeState) -> None:
        self._ph_loading = False
        if st.error and self._ph_good is not None:
            # keep showing the last good lists (however many reads fail in a row), with the problem on top
            import copy
            keep = copy.copy(self._ph_good)
            keep.error = st.error
            st = keep
        elif not st.error:
            self._ph_good = st
        self.ph = st
        try:
            self._render_pihole(st)
        except NoMatches:          # the screen is closing
            return
        if self.snap:
            self._render_attention(self.snap)
            self._render_glance(self.snap)

    @work(thread=True, group="snapshot")
    def _collect(self) -> None:
        if self.remote is not None:
            from .remote import diagnose, ssh_problem
            r = self.remote.run("true", timeout=self.remote.connect_timeout + 4)
            if ssh_problem(r):
                d = diagnose(self.remote)
                if not d.ssh_ok:
                    self.call_from_thread(self._show_down, d)
                    return
        def partial(part: Snapshot) -> None:      # first load: show each tab as soon as its data is in
            self.call_from_thread(self._apply_partial, part)
        try:
            snap = self.source.snapshot(on_partial=partial)
        except Exception as e:  # never let a bad read kill the screen
            snap = Snapshot(taken_at=time.time(), errors={"overview": f"Couldn't read the machine: {e}"})
        self.call_from_thread(self._apply, snap)

    def _show_down(self, d) -> None:
        self._loading = False
        if not self.pi_down:
            self.push_screen(DownScreen(self.remote, d), lambda _: self._pi_back())

    def _pi_back(self) -> None:
        self.notify("✔ The Pi answers again.", timeout=4)
        self.action_refresh()
        self.refresh_pihole()

    def _apply_partial(self, snap: Snapshot) -> None:
        if self.snap is not None and not self.snap.loading:
            return                          # the full read already landed
        self.snap = snap
        try:
            self._render_all(snap)
        except NoMatches:          # the screen is closing
            pass

    def _apply(self, snap: Snapshot) -> None:
        self._loading = False
        if self.snap and not snap.health.disks and snap.errors.get("overview"):
            snap.health = self.snap.health
        self.snap = snap
        self._render_all(snap)

    def _render_all(self, snap: Snapshot) -> None:
        self._render_overview(snap)
        self._render_containers(snap)
        self._render_services(snap)
        self._render_jobs(snap)
        self._render_listeners(snap)

    def load_details(self, kind: str, obj, target: Static) -> None:
        """Fetch one row's details in the background. One worker per tab: a newer request replaces an
        older one in the same tab, but tabs don't cancel each other."""
        if kind in ("adlist", "domain"):
            target.update(Text(self.pihole_details(obj)))
            return
        if kind in ("bigfile", "bigdir", "entry"):
            if kind == "entry" and obj.is_dir:
                target.update(Text(f"{obj.path}/\n{human(obj.size) if obj.size > 4096 else 'measuring…'}"
                                   "\n\nEnter opens it · Space selects · m menu"))
                return
            t = f"{obj.path}\n{human(obj.size)}"
            if obj.mtime:
                t += f", last changed {time.strftime('%Y-%m-%d', time.localtime(obj.mtime))}"
            if kind == "bigfile" and not obj.deletable:
                t += "\n\nThis is a system or app-data file: picc won't offer to delete it."
            target.update(Text(t + "\n\nEnter: what you can do"))
            return
        def fetch() -> None:
            try:
                if kind == "drive":
                    text = self.storage.details(obj)
                elif kind == "topblocked":
                    text = (f"{obj.domain}: blocked {obj.count:,} times in the last 24 hours.\n\n"
                            + (self.pihole.check(obj.domain) if self.pihole else ""))
                else:
                    text = self.source.details(kind, obj)
            except Exception as e:
                text = f"Couldn't load details: {e}"
            self.call_from_thread(target.update, Text(text))
        self.run_worker(fetch, thread=True, group=f"details-{kind}", exclusive=True)

    # renderers

    def _render_overview(self, s: Snapshot) -> None:
        if "health" in s.loading:
            for card in ("#cpu", "#mem", "#temp", "#uptime", "#disks"):
                self.query_one(card, Card).update(Text("loading…", style="grey58"))
            self._render_attention(s)
            self._render_glance(s)
            return
        h = s.health
        cpu = Text()
        if h.cpu_percent is None:
            cpu.append("measuring…", style="grey58")
        else:
            cpu.append_text(bar(h.cpu_percent, 70, 90, 14))
        cpu.append(f"\nload {h.load[0]:.2f} {h.load[1]:.2f} {h.load[2]:.2f}\n{h.cores} cores", style="grey70")
        self.query_one("#cpu", Card).update(cpu)

        mem = bar(h.mem_percent, 80, 90, 14)
        used = h.mem_total_kb - h.mem_available_kb
        mem.append(f"\n{human_kb(used)} of {human_kb(h.mem_total_kb)} used", style="grey70")
        self.query_one("#mem", Card).update(mem)

        if h.temp_c is None:
            temp = Text("no sensor", style="grey58")
        else:
            lvl = BAD if h.temp_c >= 80 else WARN if h.temp_c >= 70 else OK
            temp = Text(f"{h.temp_c:.0f} °C", style=STYLE[lvl] + " bold")
            temp.append({OK: "\nfine", WARN: "\nwarm: check the fan", BAD: "\nhot: it will slow down"}[lvl],
                        style="grey70")
        self.query_one("#temp", Card).update(temp)
        self.query_one("#uptime", Card).update(Text(human_duration(h.uptime_s) if h.uptime_s else "?"))

        disks = Table.grid(padding=(0, 2))
        for d in h.disks:
            disks.add_row(Text(d.mount, style="bold"), bar(d.percent, 80, 90, 24),
                          Text(f"{human_kb(d.size_kb - d.used_kb)} free of {human_kb(d.size_kb)}", style="grey70"))
        self.query_one("#disks", Card).update(disks if h.disks else Text("no disks found", style="grey58"))

        self._render_attention(s)
        self._render_glance(s)

    def attention_items(self, s: Snapshot) -> list[tuple[str, str, Text]]:
        """(tab, row key, message), worst first."""
        out: list[tuple[int, str, str, Text]] = []
        for section, msg in s.errors.items():
            out.append((0, section if section in TABS else "overview", "", coloured(f"✖ {msg}", BAD)))
        for c in s.containers:
            if c.level in (BAD, WARN):
                out.append((0 if c.level == BAD else 1, "containers", c.name,
                            coloured(f"{ICON[c.level]} container {c.name}: {container_state(c)}", c.level)))
        timer_of = {j.command: j.name for j in s.jobs if j.kind == "timer"}
        for sv in s.services:
            if sv.active == "failed":
                extra = f" (scheduled job {timer_of[sv.unit]})" if sv.unit in timer_of else ""
                out.append((0, "services", sv.unit, coloured(f"✖ service {sv.name} failed{extra}", BAD)))
        for d in s.health.disks:
            if d.percent >= 80:
                lvl = BAD if d.percent >= 90 else WARN
                out.append((0 if lvl == BAD else 1, "overview", "",
                            coloured(f"{ICON[lvl]} disk {d.mount} is {d.percent:.0f}% full", lvl)))
        h = s.health
        if h.temp_c is not None and h.temp_c >= 70:
            lvl = BAD if h.temp_c >= 80 else WARN
            out.append((0 if lvl == BAD else 1, "overview", "", coloured(f"{ICON[lvl]} running hot: {h.temp_c:.0f} °C", lvl)))
        if h.mem_percent >= 90:
            out.append((1, "overview", "", coloured(f"◐ memory is {h.mem_percent:.0f}% used", WARN)))
        out += self._pihole_attention(s)
        out.sort(key=lambda x: x[0])
        return [(tab, key, msg) for _, tab, key, msg in out]

    def _pihole_attention(self, s: Snapshot) -> list[tuple[int, str, str, Text]]:
        st = self.ph
        if st is None:
            return []
        out = []
        running = any(c.name == "pihole" and c.state == "running" for c in s.containers)
        if st.error:
            # a stopped container is already on the list; only say more when it runs but won't answer
            if running:
                out.append((0, "pihole", "", coloured(f"✖ Pi-hole: {st.error}", BAD)))
            return out
        if st.blocking == "disabled":
            if st.blocking_timer:
                out.append((1, "pihole", "", coloured(
                    f"◐ Pi-hole ad blocking is paused, back on in {human_duration(st.blocking_timer)}", WARN)))
            else:
                out.append((0, "pihole", "", coloured("✖ Pi-hole ad blocking is off (press p on the Pi-hole tab)", BAD)))
        for l in st.lists:
            if l.enabled and l.level in (BAD, WARN):
                out.append((0 if l.level == BAD else 1, "pihole-lists", l.key, coloured(
                    f"{ICON[l.level]} blocklist {l.comment or short_url(l.address, 40)}: {l.state}", l.level)))
        if st.gravity_updated and time.time() - st.gravity_updated > 8 * 86400:
            out.append((1, "pihole", "", coloured(
                f"◐ Pi-hole's blocklists were last updated {ago(st.gravity_updated)} (press g on the Pi-hole tab)", WARN)))
        return out

    def _render_attention(self, s: Snapshot) -> None:
        ol = self.query_one("#attention", OptionList)
        box = self.query_one("#attention-box")
        items = self.attention_items(s)
        highlighted = ol.highlighted
        ol.clear_options()
        if items:
            box.remove_class("good")
            box.border_title = f"Needs attention ({len(items)})"
            for i, (tab, key, msg) in enumerate(items):
                ol.add_option(Option(msg, id=f"{i}|{tab}|{key}"))
            if highlighted is not None and highlighted < len(items):
                ol.highlighted = highlighted
        elif s.loading:
            box.remove_class("good")
            box.border_title = "Needs attention"
            ol.add_option(Option(Text("Still reading the rest…", style="grey58"), id="0|overview|"))
        else:
            box.add_class("good")
            box.border_title = "Needs attention"
            ol.add_option(Option(Text("✔ All good. Nothing needs attention.", style="green"), id="0|overview|"))

    @on(OptionList.OptionSelected, "#attention")
    def _jump(self, ev: OptionList.OptionSelected) -> None:
        _, tab, key = (ev.option.id or "0|overview|").split("|", 2)
        if tab == "overview" or not key:
            if tab != "overview":
                self.action_tab(tab)
            return
        pane = self.query_one(f"#pane-{tab}", ListPane)
        if not pane.select_key(key) and not self.show_all and tab in ("services", "jobs"):
            self.action_toggle_all()      # it was hidden by the default filter
            pane.select_key(key)
        self.action_tab(tab)
        pane.select_key(key)

    def _render_glance(self, s: Snapshot) -> None:
        g = Table.grid(padding=(0, 1))
        g.add_column(style="bold", no_wrap=True)
        g.add_column()
        waiting = {"Containers": "containers", "Services": "services", "Next job": "jobs", "Jobs": "jobs",
                   "Open ports": "listeners"}

        def row(label: str, value) -> None:      # first load: say so instead of showing zeros
            g.add_row(label, Text("loading…", style="grey58") if waiting.get(label) in s.loading else value)
        g.add_row("Machine", Text(f"{s.health.hostname} ({self.source.label})"))
        g.add_row("Updated", Text(time.strftime("%H:%M:%S", time.localtime(s.taken_at))
                                  + ("   read-only" if self.read_only else ""), style="grey70"))
        if "containers" in s.errors:
            row("Containers", coloured("can't read Docker", BAD))
        else:
            running = sum(c.state == "running" for c in s.containers)
            bad = sum(c.level in (BAD, WARN) for c in s.containers)
            t = Text(f"{running} of {len(s.containers)} running")
            if bad:
                t.append(f" · {bad} with problems", style=STYLE[BAD])
            row("Containers", t)
        timed = {j.command for j in s.jobs if j.kind == "timer"}
        mine = [x for x in s.services if x.custom and x.unit not in timed]
        failed = sum(x.active == "failed" for x in s.services)
        t = Text(f"{len(mine)} of yours, {sum(x.active == 'active' for x in mine)} up")
        if failed:
            t.append(f" · {failed} failed", style=STYLE[BAD])
        row("Services", t if "services" not in s.errors else coloured("can't read systemd", BAD))
        nxt = next((j for j in s.jobs if j.kind == "timer" and j.custom and j.next_run.startswith("in ")), None)
        row("Next job", Text(f"{nxt.name} {nxt.next_run}" if nxt else "none scheduled soon"))
        row("Jobs", Text(f"{sum(j.custom for j in s.jobs)} yours, {sum(not j.custom for j in s.jobs)} system"))
        public = sum(not l.local_only for l in s.listeners)
        row("Open ports", Text(f"{len(s.listeners)} · {public} reachable from the network"))
        if self.ph is not None:
            st = self.ph
            if st.error:
                g.add_row("Pi-hole", coloured("can't read it", BAD))
            else:
                on = st.blocking == "enabled"
                t = coloured("blocking" if on else "NOT blocking", OK if on else WARN)
                t.append(f" · {st.percent:.0f}% of {st.total:,} queries blocked", style="grey70")
                g.add_row("Pi-hole", t)
        self.query_one("#glance", Card).update(g)

    @staticmethod
    def _still_loading(s: Snapshot, section: str, pane: ListPane) -> bool:
        if section in s.loading:
            pane.set_note("Loading…")
            return True
        return False

    def _render_containers(self, s: Snapshot) -> None:
        pane = self.query_one("#pane-containers", ListPane)
        if self._still_loading(s, "containers", pane):
            return
        pane.set_note(s.errors.get("containers", ""), error=True)
        rows = []
        for c in s.containers:
            rows.append((c.name, [dot(c.level), Text(c.name, style="bold"), c.group or "-",
                                  coloured(container_state(c), c.level), c.cpu or "-",
                                  c.mem.split(" / ")[0] if c.mem else "-", short_ports(c.ports) or "-",
                                  Text(c.image, style="grey70")], c))
        # problems first, then by group
        rows.sort(key=lambda r: ({BAD: 0, WARN: 1, OK: 2, IDLE: 3}[r[2].level],))
        pane.show(rows)

    def _service_visible(self, sv: Service) -> bool:
        return (self.show_all or sv.custom or sv.active == "failed" or sv.name in KEY_SERVICES) \
            and sv.load != "not-found"

    def _render_services(self, s: Snapshot) -> None:
        pane = self.query_one("#pane-services", ListPane)
        if self._still_loading(s, "services", pane):
            return
        shown = [x for x in s.services if self._service_visible(x)]
        hidden = len(s.services) - len(shown)
        if "services" in s.errors:
            pane.set_note(s.errors["services"], error=True)
        elif hidden:
            pane.set_note(f"Showing yours and the important ones. {hidden} more system services hidden: "
                          "press a to show all.")
        else:
            pane.set_note("")
        timed = {j.command for j in s.jobs if j.kind == "timer"}
        shown.sort(key=lambda x: (x.active != "failed", not x.custom, x.name.lower()))
        pane.show([(x.unit, [dot(x.level), Text(x.name, style="bold"),
                             coloured(service_state(x, x.unit in timed), x.level),
                             "yours" if x.custom else "", Text(x.description, style="grey70")], x)
                   for x in shown])

    def _render_jobs(self, s: Snapshot) -> None:
        pane = self.query_one("#pane-jobs", ListPane)
        if self._still_loading(s, "jobs", pane):
            return
        shown = [j for j in s.jobs if self.show_all or j.custom or j.failed]
        hidden = len(s.jobs) - len(shown)
        if "jobs" in s.errors:
            pane.set_note(s.errors["jobs"], error=True)
        elif hidden:
            pane.set_note(f"Showing your jobs. {hidden} of the system's own housekeeping jobs hidden: "
                          "press a to show all.")
        else:
            pane.set_note("")
        pane.show([(j.key, [dot(j.level), Text(j.name, style="bold"),
                            "timer" if j.kind == "timer" else "cron", j.schedule,
                            j.next_run or "-", coloured("failed", BAD) if j.failed else (j.last_run or "-"),
                            Text(j.command if len(j.command) <= 60 else j.command[:59] + "…", style="grey70")], j)
                   for j in shown])

    def _render_listeners(self, s: Snapshot) -> None:
        pane = self.query_one("#pane-listeners", ListPane)
        if self._still_loading(s, "listeners", pane):
            return
        pane.set_note(s.errors.get("listeners", ""), error=True)
        pane.show([(l.key, [dot(l.level), Text(str(l.port), style="bold"), l.proto,
                            what_is(l), l.owner or l.process or "unknown",
                            coloured(l.reach, l.level)], l)
                   for l in s.listeners])

    def _render_pihole(self, st: PiholeState | None) -> None:
        summary = self.query_one("#ph-summary", Static)
        panes = {k: self.query_one(f"#pane-{k}", ListPane) for k in PIHOLE_PANES}
        summary.set_class(False, "warn")
        summary.set_class(False, "bad")
        if st is None:
            summary.update(Text("Pi-hole isn't connected here.", style="grey58"))
            return
        t = Text()
        if st.error:
            summary.add_class("bad")
            t.append(f"✖ {st.error}", style=STYLE[BAD])
            if st.lists or st.domains:
                t.append(f"\nShowing what picc read {ago(st.taken_at)}.", style="grey58")
        else:
            if st.blocking == "enabled":
                t.append("● Ad blocking is on", style=STYLE[OK] + " bold")
            elif st.blocking == "disabled":
                summary.add_class("warn")
                t.append("◐ Ad blocking is PAUSED", style=STYLE[WARN] + " bold")
                if st.blocking_timer:
                    t.append(f", back on by itself in {human_duration(st.blocking_timer)}", style=STYLE[WARN])
            else:
                t.append(f"? Ad blocking: {st.blocking}", style=STYLE[WARN])
            t.append(f"   {st.total:,} queries in the last 24 h, {st.blocked:,} blocked ({st.percent:.1f}%)",
                     style="grey70")
            on = sum(l.enabled for l in st.lists)
            t.append(f"\n{st.gravity_domains:,} domains blocked from {on} list{'s' if on != 1 else ''}, "
                     f"updated {ago(st.gravity_updated)}", style="grey70")
            t.append("    ] next list", style="grey50")
        summary.update(t)

        lists = panes["pihole-lists"]
        lists.set_note("Changes to lists take effect after a gravity update (g).")
        lists.show([(l.key, [dot(l.level), Text(short_url(l.address), style="bold"),
                             f"{l.number:,}" if l.number else "-", coloured(l.state, l.level),
                             ago(l.updated) if l.updated else "-", Text(l.comment, style="grey70")], l)
                    for l in st.lists])

        doms = panes["pihole-domains"]
        allowed = [d for d in st.domains if d.allowed]
        doms.set_note(f"{len(allowed)} allowed domain{'s' if len(allowed) != 1 else ''} shown read-only (🔒): "
                      "picc never changes the allowlist." if allowed else "")
        ordered = sorted(st.domains, key=lambda d: (d.allowed, d.domain))
        doms.show([(d.key, [dot(d.level), Text(d.domain, style="bold"),
                            coloured("allowed 🔒", OK) if d.allowed else coloured("blocked", WARN),
                            "pattern (regex)" if d.kind == "regex" else "exact",
                            "yes" if d.enabled else coloured("off", IDLE), Text(d.comment, style="grey70")], d)
                   for d in ordered])

        top = panes["pihole-top"]
        top.set_note("" if st.top else "Nothing blocked in the last 24 hours.")
        top.show([(d.key, [dot(BAD), Text(d.domain, style="bold"), f"{d.count:,}"], d) for d in st.top])

    def pihole_details(self, obj) -> str:
        if isinstance(obj, AdList):
            return "\n".join([
                f"{obj.comment or 'Blocklist'}",
                f"Address: {obj.address}",
                f"Status:  {obj.state}" + (f"   ({obj.invalid:,} lines it couldn't read)" if obj.invalid else ""),
                f"Domains: {obj.number:,}" if obj.number else "Domains: none yet",
                f"Last downloaded: {time.strftime('%Y-%m-%d %H:%M', time.localtime(obj.updated)) if obj.updated else 'never'}",
                "",
                "Enter: switch it off or on, or remove it. g downloads every list again.",
            ])
        if isinstance(obj, DomainEntry):
            what = "Allowed" if obj.allowed else "Blocked"
            lines = [f"{obj.domain}",
                     f"{what}, {'pattern (regex)' if obj.kind == 'regex' else 'exact match'}"
                     + ("" if obj.enabled else ", switched off"),
                     f"Comment: {obj.comment or '-'}", ""]
            if obj.allowed:
                lines.append("🔒 " + READ_ONLY_ALLOW)
            else:
                lines.append("Enter: remove the block, or switch it off for now. c checks any domain.")
            return "\n".join(lines)
        return ""

    # actions

    async def action_quit(self) -> None:
        """Quitting while an action runs: it would still finish, but you'd never see if it worked.
        So say what's running and quit on the second q."""
        if self.busy and not self._quit_armed:
            self._quit_armed = True
            self.set_timer(5, lambda: setattr(self, "_quit_armed", False))
            self.notify(f"Still running: {', '.join(self.busy)}. It finishes on its own, but you won't see "
                        "whether it worked. Press q again to quit anyway.", severity="warning", timeout=5)
            return
        self.exit()

    def check_action(self, action: str, parameters) -> bool | None:
        """Only show keys that do something on this tab (Show all: Services and Scheduled; Search:
        every tab but Overview; the Pi-hole keys: the Pi-hole tab, and changes not in read-only mode)."""
        tab = self.tab
        if action == "toggle_all":
            return tab in ("services", "jobs")
        if action == "search":
            return tab != "overview"
        if action.startswith("ph_"):
            if tab != "pihole" or self.pihole is None:
                return False
            return action == "ph_check" or not self.read_only
        if action.startswith("st_"):
            if tab != "storage" or self.storage is None:
                return False
            return action != "st_clean" or not self.read_only
        if action == "next_list":
            return tab in INNER
        return True

    @on(TabbedContent.TabActivated)
    def _tab_changed(self, ev: TabbedContent.TabActivated) -> None:
        self.refresh_bindings()
        if ev.tabbed_content.id == "tabs" and self.tab == "pihole" and time.time() - self._ph_last > 5:
            self.refresh_pihole()
        if ev.tabbed_content.id == "tabs" and self.tab == "storage" and time.time() - self._st_last > 5:
            self.refresh_storage()

    def action_tab(self, tab: str) -> None:
        """tab: an outer tab, or one of the Pi-hole lists ("pihole-domains")."""
        outer = tab.split("-")[0]
        self.query_one("#tabs", TabbedContent).active = outer
        if outer in INNER and tab != outer:
            self.query_one(INNER[outer][0], TabbedContent).active = tab
        pane = self._active_pane()
        if pane:
            pane.table.focus()
        else:
            self.query_one("#attention", OptionList).focus()

    def _active_pane(self) -> ListPane | None:
        tab = self.tab
        if tab in INNER:
            sel, panes = INNER[tab]
            tab = self.query_one(sel, TabbedContent).active or panes[0]
        return self.query_one(f"#pane-{tab}", ListPane) if tab != "overview" else None

    def action_next_list(self) -> None:
        if self.tab not in INNER:
            return
        sel, panes = INNER[self.tab]
        inner = self.query_one(sel, TabbedContent)
        i = panes.index(inner.active) if inner.active in panes else -1
        self.action_tab(panes[(i + 1) % len(panes)])

    # Pi-hole: block, check, add a list, gravity, pause. Every change still goes through ConfirmScreen.

    def _current_domain(self) -> str:
        pane = self._active_pane()
        obj = pane.current if pane else None
        if isinstance(obj, TopDomain) or (isinstance(obj, DomainEntry) and obj.kind == "exact"):
            return obj.domain
        return ""

    def action_ph_block(self) -> None:
        self.push_screen(AskScreen("Block a domain", "e.g. ads.example.com",
                                   "Every device that uses Pi-hole stops reaching it. You'll see the change "
                                   "before it's made."), self._block_typed)

    def _block_typed(self, text: str | None) -> None:
        if not text:
            return
        domain = clean_domain(text)
        if not domain:
            self.notify(f"“{text}” isn't a domain name (like ads.example.com).", severity="error", timeout=5)
            return
        st = self.ph or PiholeState()
        if domain in st.allowed:
            self.notify(f"{domain} is on your allowlist, and the allowlist wins, so blocking it would do nothing. "
                        "picc doesn't change the allowlist.", severity="warning", timeout=8)
            return
        if any(d.domain == domain and d.type == "deny" and d.kind == "exact" for d in st.domains):
            self.notify(f"{domain} is already on your blocked list.", timeout=4)
            return
        self._confirm(block_domain_action(domain))

    def action_ph_check(self) -> None:
        self.push_screen(AskScreen("Check a domain", "e.g. ads.example.com",
                                   "See whether Pi-hole blocks it, and which list or entry does.",
                                   self._current_domain()), self._check_typed)

    def _check_typed(self, text: str | None) -> None:
        if not text:
            return
        domain = clean_domain(text)
        if not domain:
            self.notify(f"“{text}” isn't a domain name (like ads.example.com).", severity="error", timeout=5)
            return
        self._show_check(domain)

    def _show_check(self, domain: str) -> None:
        self.notify(f"Checking {domain}…", timeout=2)

        def fetch() -> None:
            try:
                text = self.pihole.check(domain)
            except Exception as e:
                text = f"Couldn't check it: {e}"
            self.call_from_thread(self.push_screen, InfoScreen(f"Is {domain} blocked?", text))
        self.run_worker(fetch, thread=True, group="ph-check", exclusive=True)

    def action_ph_addlist(self) -> None:
        self.push_screen(AskScreen("Add a blocklist", "https://…/hosts.txt",
                                   "The address of a list file (hosts or domains format). Its domains get blocked "
                                   "after the next gravity update."), self._list_typed)

    def _list_typed(self, url: str | None) -> None:
        if not url:
            return
        st = self.ph or PiholeState()
        problem = looks_like_list(url, st.allowed)
        if problem:
            self.notify(problem, severity="error", timeout=8)
            return
        if any(l.address == url for l in st.lists):
            self.notify("That list is already there.", timeout=4)
            return
        self._confirm(add_list_action(url))

    def action_ph_gravity(self) -> None:
        self._confirm(gravity_action(self.pihole.gravity_command()))

    def action_ph_pause(self) -> None:
        st = self.ph
        if st is None or st.error or st.blocking not in ("enabled", "disabled"):
            self.notify("Pi-hole's blocking state isn't known yet: refresh (r) and try again.", timeout=4)
            return
        self._confirm(blocking_action(st.blocking == "enabled"))

    def _confirm(self, a: Action) -> None:
        def go(ok: bool) -> None:
            if not ok:
                return
            if a.id == "gravity":
                self.push_screen(LogScreen(self.pihole, a, "Updating gravity: downloading every blocklist"),
                                 lambda _: self.set_timer(1.0, self.refresh_pihole))
            else:
                self._run_action(a)
        self.push_screen(ConfirmScreen(a, a.command), go)

    def action_search(self) -> None:
        pane = self._active_pane()
        if pane:
            pane.query_one(Input).focus()

    def action_unsearch(self) -> None:
        pane = self._active_pane()
        if pane:
            inp = pane.query_one(Input)
            if inp.has_focus and inp.value:
                inp.value = ""
            pane.table.focus()

    def action_toggle_all(self) -> None:
        self.show_all = not self.show_all
        self.notify("Showing everything" if self.show_all else "Showing yours and the important ones",
                    timeout=2)
        if self.snap:
            self._render_services(self.snap)
            self._render_jobs(self.snap)

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    # running actions: menu -> confirm -> run in the background -> toast -> refresh

    def _describe(self, kind: str, obj) -> str:
        if kind == "adlist":
            return f"Blocklist {obj.comment or ''}\n{obj.address}"
        if kind == "domain":
            return f"Blocked domain {obj.domain}"
        if kind == "topblocked":
            return f"{obj.domain} (blocked {obj.count:,} times in 24 h)"
        if kind in ("bigfile", "bigdir"):
            return f"{human(obj.size)}  {obj.path}"
        name = getattr(obj, "name", "") or getattr(obj, "unit", "")
        if kind == "listener":
            return f"Port {obj.port}/{obj.proto}"
        return {"container": "Container", "service": "Service", "job": "Scheduled job"}.get(kind, "") + f" {name}"

    def open_actions(self, kind: str, obj) -> None:
        acts = actions_for(kind, obj, me=getattr(self.source, "me", ""), read_only=self.read_only)
        if kind == "drive":
            self.open_dir(obj.mount)
            return
        if kind == "entry":
            if self.query_one("#pane-storage-browse", ListPane)._current_key == "e:..":
                self.action_br_up()
            elif obj.is_dir:
                self.open_dir(obj.path)
            else:
                self.action_br_menu()
            return
        if kind == "domain" and obj.allowed:
            self.notify("🔒 " + READ_ONLY_ALLOW, timeout=6)
            return
        if not acts:
            self.notify("Nothing to do here." + (" (read-only mode)" if self.read_only else ""), timeout=2)
            return
        self.push_screen(ActionMenu(self._describe(kind, obj), acts), self._picked)

    def open_logs(self, kind: str, obj) -> None:
        logs = next((a for a in actions_for(kind, obj, me=getattr(self.source, "me", "")) if a.id == "logs"), None)
        if logs is None:
            self.notify("No live logs for this one.", timeout=2)
            return
        self.push_screen(LogScreen(self.source, logs))

    def _picked(self, a: Action | None) -> None:
        if a is None:
            return
        if a.id == "logs":
            self.push_screen(LogScreen(self.source, a))
        elif a.id == "goto":
            self._goto_owner(a.target)
        elif a.id == "check":
            self._show_check(a.target)
        elif a.id == "scanhere":
            self._scan("dirs", a.target)
        elif a.id == "browse":
            self.open_dir(a.target)
        else:
            sudo = "sudo " if a.root and not getattr(self.source, "is_root", False) and not a.edit_cron else ""
            self.push_screen(ConfirmScreen(a, sudo + a.command),
                             lambda ok: self._run_action(a) if ok else None)

    def _goto_owner(self, owner: str) -> None:
        """Jump to the container or service that owns a port, even when the default filter or a
        search hides it."""
        snap = self.snap or Snapshot()
        found = None
        if any(c.name == owner for c in snap.containers):
            found = ("containers", owner)
        elif any(sv.unit == f"{owner}.service" for sv in snap.services):
            found = ("services", f"{owner}.service")
        if not found:
            self.notify(f"{owner} isn't in the lists.", timeout=2)
            return
        tab, key = found
        pane = self.query_one(f"#pane-{tab}", ListPane)
        search = pane.query_one(Input)
        if search.value:
            search.value = ""
            pane._rebuild()
        if key not in pane.objects and not self.show_all:
            self.action_toggle_all()           # a system service the default view hides
        self.action_tab(tab)
        pane.select_key(key)

    def _run_action(self, a: Action, retried: bool = False) -> None:
        self.notify(f"{question(a).rstrip('?')}…", timeout=2)
        self.busy.append(question(a).rstrip("?"))

        def work_() -> None:
            try:
                r = self.pihole.perform(a.api) if a.api else self.source.perform(a)
            except Exception as e:
                from .source import Result
                r = Result(1, "", str(e))
            self.call_from_thread(self._action_done, a, r, retried)
        self.run_worker(work_, thread=True, group="action")

    def _action_done(self, a: Action, r, retried: bool) -> None:
        what = question(a).rstrip("?")
        if what in self.busy:
            self.busy.remove(what)
        if a.api:
            self.set_timer(0.5, self.refresh_pihole)
        if a.id == "deletemany":
            gone = shlex.split(a.command)[3:]
            for p in gone:
                self.marked.pop(p, None)
            if r.rc == 0 and hasattr(self.storage, "forget"):
                self.storage.forget(gone)          # demo mode: make the made-up files go away too
            if self.browse_path:
                self.open_dir(self.browse_path)
        if r.rc == 0 and a.id == "delete":
            pane = self.query_one("#pane-storage-files", ListPane)
            gone = a.command.split("-- ", 1)[-1]
            pane.show([it for it in pane.items if not (isinstance(it[2], BigItem) and shlex.quote(it[2].path) == gone)])
        if r.rc == 0:
            self.notify(f"✔ {a.target} {a.done or 'done'}", timeout=6 if a.api else 4)
            self.set_timer(1.0, self.action_refresh)
            return
        if needs_password(r) and self.remote is not None:
            self.notify(f"✖ {question(a).rstrip('?')}: sudo on the Pi wants a password, and picc can't type it "
                        "over SSH. Allow passwordless sudo for your Pi user, or run picc on the Pi.",
                        severity="error", timeout=10)
            return
        if needs_password(r) and not retried and self._ask_sudo_password():
            self._run_action(a, retried=True)
            return
        self.notify(f"✖ {question(a).rstrip('?')} failed: {action_error(r)}", severity="error", timeout=10)
        self.set_timer(1.0, self.action_refresh)

    def _ask_sudo_password(self) -> bool:
        """Step aside so sudo can ask for your password in the terminal, then come back."""
        try:
            with self.suspend():
                print("\npicc: sudo needs your password for this action.\n")
                ok = subprocess.run(["sudo", "-v"]).returncode == 0
            return ok
        except Exception:      # can't suspend here (e.g. a headless test)
            return False
