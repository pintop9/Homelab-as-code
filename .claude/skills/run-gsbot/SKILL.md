---
name: run-gsbot
description: Run, drive, test or try out the gsbot Telegram bot without Telegram. Use when asked to run the bot, try a command or button, check that a /command works, crawl every button, screenshot a bot reply, or run the bot's tests.
---

# Run gsbot (the Telegram bot)

The bot lives in `scripts/gsbot/`: every command below starts with `cd scripts/gsbot` from the
repo root, and file names (`tgsim.py`, `venv/`, `tests/`) are relative to that folder. The bot
is driven by **`tgsim.py`** (already in the repo): it builds the real app (`gsbot2.build_app()`, every handler) against a fake Telegram
in-process and prints the chat as text, with buttons in `[brackets]`. No token, nothing is
sent, demo mode on by default. That transcript is the "screenshot".

## Prerequisites

The bot's venv already exists on the Pi: `scripts/gsbot/venv/` with python-telegram-bot 22.x.
**Always use `venv/bin/python`**: the system `python3` has no `telegram` module.

## Run (agent path): tgsim

```bash
cd scripts/gsbot
venv/bin/python tgsim.py /start "tap:Downloads" "expect:Seeding"     # ~10 s
venv/bin/python tgsim.py /status "expect:NOPE"                       # fails → exit 1
venv/bin/python tgsim.py --crawl 40 --problems-only                  # press 40 buttons, report breakage
```

Steps: `/cmd` or any text (a message from the owner), `tap:Label` (newest button whose label
contains Label), `cb:data`, `location:lat,lon`, `as:12345` / `as:owner`, `wait:2`,
`expect:text`, `expect-not:text`. Useful flags: `--data` (show callback data), `--raw` (HTML as
sent), `--json`, `--bot-output` (bot's own prints), `--file steps.txt`.

Exit 0 = every expect passed and Telegram would accept every reply; exit 1 otherwise
(`❌ … problem(s)` on the last line). The first thing printed is always `👤 /demo`: the sim
turns demo mode on before your steps.

## Direct invocation (one function, no bot)

Most PRs touch one module. Import it and call it from inside `scripts/gsbot/` with an empty env:

```bash
cd scripts/gsbot
env -i PATH=$PATH HOME=$HOME venv/bin/python -c "
import top_view
print(top_view.verdict(35.0, 60.0, 55.0))
print(top_view.render()[:400])"
```

`env -i` keeps the parent shell's settings out. Do **not** `import gsbot2` this way: at import it
reads the real `.env` (secrets) into `os.environ`; use tgsim, which copies the code to a temp dir
and strips every `.env.example` key first.

## Test

```bash
cd scripts/gsbot
venv/bin/python -m py_compile *.py && echo COMPILE_OK     # must pass: a syntax error kills the bot
venv/bin/python -m unittest discover -s tests             # 374 tests, ~100 s on the Pi
```

Same commands as `.github/workflows/bot-check.yml`.

## Run (human path)

The real bot is the `gsbot` systemd service. **Never restart it yourself** (under `/claude` that
kills your own session): ask the owner to use `/fix` → Restart.

## Gotchas

- `python3 tgsim.py …` (as CLAUDE.md writes it) fails with `ModuleNotFoundError: No module named
  'telegram'` from `/tmp/tgsim-*/demo.py`. Use `venv/bin/python`.
- `expect:` checks only the bot's reply to the **previous** step, not the whole chat.
- tgsim never runs background jobs (alerts, monitors, schedulers): test those by calling the
  job function directly.
- The unit tests print lines like `[vpn] guard recreated jackett onto the VPN (failed: )`: that's
  mocked output, not a failure. Look for the final `OK`.
- `top_view.render()` reads this machine's live `/proc` and Docker: read-only, but results vary.
