#!/usr/bin/env python3
"""Drive picc headless: press keys, then save what the screen shows (txt + svg + png).

Runs the real CommandCenter app under Textual's test pilot (no terminal, no tmux needed),
with demo data by default, so it is safe anywhere, including on the Pi.

    PYTHONPATH=. ~/.local/share/picc/venv/bin/python \
        .claude/skills/run-picc/driver.py  wait:1 ss:overview  key:2 wait:1 ss:containers

Steps (in order)
    key:K           press a key (Textual names: 2, q, enter, escape, down, slash, question_mark…)
    type:text       type text, one key per character
    wait:S          let the app run S seconds (refresh workers need ~1 s after start)
    ss:NAME         save OUT/NAME.txt, OUT/NAME.svg and, if Pillow is installed, OUT/NAME.png
    text            print the current screen as plain text
    expect:text     exit 1 unless the screen contains text
    expect-not:text exit 1 if it does

Options
    --out DIR       where screenshots go (default /tmp/picc-shots)
    --size WxH      terminal size (default 140x45)
    --read-only     same as picc --read-only
    --live          use this machine's real data (LocalRunner) instead of demo data.
    --pi USER@HOST  real data from another machine over SSH (SSHRunner), like picc --pi.
                    Reads only, but actions still run if you confirm one: don't on the Pi.
"""
from __future__ import annotations

import argparse
import asyncio
import io
import os
import sys

from rich.console import Console
from rich.segment import Segment


def screen_console(app) -> Console:
    w, h = app.size
    con = Console(width=w, height=h, file=io.StringIO(), force_terminal=True,
                  color_system="truecolor", record=True, legacy_windows=False, safe_box=False)
    con.print(app.screen._compositor.render_update(full=True, screen_stack=app._background_screens))
    return con


def screen_text(app) -> str:
    return screen_console(app).export_text(clear=False)


def save_png(con: Console, path: str) -> bool:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return False
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
    font = ImageFont.truetype(font_path, 14) if os.path.exists(font_path) else ImageFont.load_default()
    cw, ch = 9, 18
    lines = list(Segment.split_and_crop_lines(con._record_buffer, con.width, pad=True))
    img = Image.new("RGB", (con.width * cw, max(1, len(lines)) * ch), (12, 12, 12))
    d = ImageDraw.Draw(img)
    for y, line in enumerate(lines):
        x = 0
        for seg in line:
            if seg.control:
                continue
            st = seg.style
            fg, bg = (220, 220, 220), None
            if st is not None:
                if st.color is not None:
                    fg = tuple(st.color.get_truecolor())
                if st.bgcolor is not None:
                    bg = tuple(st.bgcolor.get_truecolor())
                if st.reverse:
                    fg, bg = (bg or (12, 12, 12)), fg
            for chr_ in seg.text:
                px = x * cw
                if bg:
                    d.rectangle([px, y * ch, px + cw - 1, y * ch + ch - 1], fill=bg)
                if chr_.strip():
                    d.text((px, y * ch + 1), chr_, font=font, fill=tuple(fg))
                x += 1
    img.save(path)
    return True


async def run(steps, out, size, read_only, live, pi="") -> int:
    from picc.app import CommandCenter
    if live or pi:
        from picc.source import LiveSource, LocalRunner
        from picc.pihole import PiholeSource
        from picc.storage import StorageSource
        from picc.remote import SSHRunner
        runner = SSHRunner(pi) if pi else LocalRunner()
        app = CommandCenter(LiveSource(runner), refresh_s=60, read_only=read_only,
                            pihole=PiholeSource(runner), storage=StorageSource(runner),
                            remote=runner if pi else None)
    else:
        from picc.demo import DemoSource
        from picc.pihole import DemoPihole
        from picc.storage import DemoStorage
        app = CommandCenter(DemoSource(seed=1), refresh_s=60, read_only=read_only,
                            pihole=DemoPihole(), storage=DemoStorage())
    os.makedirs(out, exist_ok=True)
    failed = 0
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        for step in steps:
            kind, _, arg = step.partition(":")
            if kind == "key":
                await pilot.press(arg)
            elif kind == "type":
                await pilot.press(*list(arg))
            elif kind == "wait":
                await asyncio.sleep(float(arg or 1))
            elif kind == "ss":
                await pilot.pause()
                base = os.path.join(out, arg or "shot")
                con = screen_console(app)
                with open(base + ".txt", "w") as f:
                    f.write(con.export_text(clear=False))
                with open(base + ".svg", "w") as f:
                    f.write(app.export_screenshot())
                png = save_png(con, base + ".png")
                print(f"📸 {base}.txt/.svg" + ("/.png" if png else "  (no Pillow: no .png)"))
            elif kind == "text":
                await pilot.pause()
                print(screen_text(app))
            elif kind in ("expect", "expect-not"):
                await pilot.pause()
                found = arg in screen_text(app)
                if found != (kind == "expect"):
                    failed += 1
                    print(f"❌ {step}")
                else:
                    print(f"✅ {step}")
            else:
                print(f"? unknown step {step!r}", file=sys.stderr)
                return 2
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("steps", nargs="*")
    ap.add_argument("--out", default="/tmp/picc-shots")
    ap.add_argument("--size", default="140x45")
    ap.add_argument("--read-only", action="store_true")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--pi", default="", metavar="USER@HOST", help="real data over SSH, like picc --pi")
    a = ap.parse_args()
    w, h = (int(v) for v in a.size.lower().split("x"))
    return asyncio.run(run(a.steps, a.out, (w, h), a.read_only, a.live, a.pi))


if __name__ == "__main__":
    sys.exit(main())
