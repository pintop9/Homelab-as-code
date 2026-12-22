---
name: run-picc
description: Run, drive, screenshot or test picc (Pi Command Center), the Textual terminal dashboard. Use when asked to run picc, open a tab, press keys in it, try an action dialog, take a screenshot of the dashboard, or run its tests.
---

# Run picc (Pi Command Center)

Paths are relative to the **repo root** (picc is imported as the `picc` package, so commands
run from there with `PYTHONPATH=.`). picc is a Textual TUI. Drive it with
**`.claude/skills/run-picc/driver.py`**: it runs the real `CommandCenter` under Textual's
test pilot (no terminal, no tmux), presses keys, and saves the screen as `.txt`, `.svg` and
`.png`. Demo data by default, so it's safe anywhere.

## Prerequisites

```bash
picc/install.sh                                        # venv at ~/.local/share/picc/venv + ~/.local/bin/picc
~/.local/share/picc/venv/bin/python -m pip install --quiet pillow   # only for .png screenshots
```

Pillow is optional: without it the driver still writes `.txt` and `.svg` (it says `no Pillow`).
PNGs use `/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf`.

## Run (agent path): driver.py

```bash
PY=~/.local/share/picc/venv/bin/python
D=.claude/skills/run-picc/driver.py

# tabs + help, screenshots in /tmp/picc-shots/{overview,containers,help}.{txt,svg,png}
PYTHONPATH=. $PY $D wait:1 ss:overview key:2 wait:1 ss:containers key:question_mark ss:help key:escape

# a real flow: search sonarr → action menu → Stop → confirm dialog → cancel
PYTHONPATH=. $PY $D wait:1 key:2 wait:1 key:slash type:sonarr key:enter key:enter wait:0.5 \
  "expect:Enter picks" key:down key:enter wait:0.5 ss:confirm key:escape wait:0.3 "expect-not:Enter picks"

# this machine's real data, look-only
PYTHONPATH=. $PY $D --live --read-only wait:4 key:2 wait:3 ss:live "expect:gluetun"
```

Steps: `key:K` (Textual key names: `1`–`7` tabs, `slash`, `enter`, `escape`, `down`,
`question_mark`, `q`), `type:text`, `wait:S`, `ss:NAME`, `text` (print the screen),
`expect:text`, `expect-not:text`. Options: `--out DIR` (default `/tmp/picc-shots`),
`--size 140x45`, `--read-only`, `--live`, `--pi USER@HOST` (real data over SSH, e.g. `user@hermes`:
a Windows PC through WSL; pair it with `--read-only` too). Exit 1 if any expect fails. Open the `.png` with the
Read tool to look at it; the `.txt` is greppable. Each run takes ~10 s.

## Test

```bash
PYTHONPATH=. ~/.local/share/picc/venv/bin/python -m unittest discover -s picc/tests -t .
```

87 tests, **~6 minutes on the Pi** (the app tests are slow): run it in the background with a
long timeout. CI: `.github/workflows/picc-check.yml`. Use the venv Python: with system `python3`
it "passes" in 0.1 s with `OK (skipped=25)`, because the app tests skip without Textual.

## Run (human path)

`picc` (this machine), `picc --demo` (made-up data), `picc --pi user@host` (from the PC). Needs a
real terminal; useless to an agent: use the driver.

## Gotchas

- `--live` reads are harmless, but a confirmed action runs for real (`docker stop …`). On the Pi,
  pair `--live` with `--read-only`, and never send `enter` on a ConfirmScreen's action button.
- There's no header: the title "Pi Command Center" is **not** on screen. Expect on tab names
  (`Containers`) or content instead.
- `expect:` matches anywhere on screen, including the details pane: after closing the action menu,
  `expect-not:Restart` still fails because the details pane says "Restart policy". Pick text only
  the thing you're checking shows (`Enter picks` for the action menu).
- After start, data loads in a worker: `wait:1` (demo) or `wait:4` (`--live`) before the first `ss`.
- The search box takes `enter` to apply and move focus to the table; the next `enter` opens the
  selected row's action menu.
- Modal screenshots (menus, dialogs) show the dialog on a blank background, not over the dimmed
  app: that's the export, not a bug.
