"""
pcpower.py: /pc, see which OS the dual-boot PC is running and switch it from Telegram

  /pc                 status + buttons: reboot into the other OS, restart, shut down

How it reaches the PC: over SSH with the bot's own key (~/.ssh/pc_power_ed25519). On the PC
that key can only run pc/pc-power (Pop!_OS) or pc/pc-power.ps1 (Windows), which accept exactly
status / wsl-start / wsl-stop / wsl-restart / reboot-linux / reboot-windows / reboot / shutdown,
and only from the Pi's address.
"Reboot into the other OS" sets the firmware's one-time BootNext (efibootmgr / bcdedit), so the
normal boot order is unchanged. Set it up once per OS: pc/install-linux.sh, pc/install-windows.ps1
(pc/README.md). They write ~/.ssh/pc_hosts and ~/.ssh/pc_known_hosts here on the Pi.

Settings (.env, all optional):
  PC_SSH_KEY          default ~/.ssh/pc_power_ed25519
  PC_HOSTS_FILE       default ~/.ssh/pc_hosts   (lines: <linux|windows> <host> <port> <user>)

Callback prefix "pc:"
"""
from __future__ import annotations

import asyncio
import html
import os
import socket
import subprocess
import time
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

OWNER_ID = int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")
SSH_DIR = Path.home() / ".ssh"
KEY = Path(os.path.expanduser(os.environ.get("PC_SSH_KEY") or str(SSH_DIR / "pc_power_ed25519")))
HOSTS_FILE = Path(os.path.expanduser(os.environ.get("PC_HOSTS_FILE") or str(SSH_DIR / "pc_hosts")))
KNOWN = SSH_DIR / "pc_known_hosts"
NAMES = {"linux": "🐧 Pop!_OS", "windows": "🪟 Windows"}
ACTIONS = {   # button id → (command for pc-power, confirm text, done text)
    "wslon": ("wsl-start", "Start Hermes on Windows (WSL)?", "Starting Hermes WSL…"),
    "wslrst": ("wsl-restart", "Restart Hermes on Windows (WSL)?", "Restarting Hermes WSL…"),
    "wsloff": ("wsl-stop", "Stop Hermes on Windows (WSL)?", "Stopping Hermes WSL…"),
    "lin": ("reboot-linux", "Reboot into Pop!_OS?", "Rebooting into Pop!_OS…"),
    "win": ("reboot-windows", "Reboot into Windows?", "Rebooting into Windows…"),
    "rst": ("reboot", "Restart the PC (same OS)?", "Restarting…"),
    "off": ("shutdown", "Shut the PC down? Hermes and the local AI stop until you turn it on.",
            "Shutting down…"),
}
BOOT_WAIT = 300   # seconds to wait for the PC to come back after a reboot
WSL_WAIT = 300    # pc-power waits up to 2 min per step for WSL (longer when it has to unstick it)
STUCK = "status check hangs"   # Windows answers SSH, but pc-power's status never replies (WSL stuck)


def _hosts() -> list[tuple[str, str, int, str]]:
    """The OSes the installers registered: (os, host, port, user)."""
    out = []
    try:
        for line in HOSTS_FILE.read_text().splitlines():
            parts = line.split()
            if len(parts) == 4 and parts[0] in NAMES and parts[2].isdigit():
                out.append((parts[0], parts[1], int(parts[2]), parts[3]))
    except OSError:
        pass
    return out


def _port_open(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _ssh(entry: tuple[str, str, int, str], command: str, timeout: int = 20) -> tuple[bool, str]:
    _, host, port, user = entry
    cmd = ["ssh", "-i", str(KEY), "-p", str(port), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
           "-o", f"UserKnownHostsFile={KNOWN}", "-o", "StrictHostKeyChecking=yes",
           "-o", "ConnectTimeout=5", f"{user}@{host}", command]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "no answer"
    text = (r.stdout or "").strip() or (r.stderr or "").strip()
    first = text.splitlines()[0] if text else ""
    if r.returncode == 0 and first.startswith("OK"):
        return True, first[2:].strip()
    # a reboot/shutdown can drop the connection before the reply arrives
    if command != "status" and r.returncode == 255 and "closed" in text.lower():
        return True, ""
    if "Host key verification failed" in text:
        return False, ("its SSH host key isn't the one the installer registered (reinstalled? or not this PC). "
                       "Re-run the pc/ installer on that OS.")
    if "Permission denied" in text:
        return False, "the bot's key isn't accepted there. Re-run the pc/ installer on that OS."
    return False, (first[3:].strip() if first.startswith("ERR") else text[-300:]) or f"exit {r.returncode}"


def find_running() -> tuple[tuple[str, str, int, str] | None, str]:
    """(entry of the OS that's up, its status line), or (None, why)."""
    hosts = _hosts()
    if not hosts:
        return None, "not set up"
    for entry in hosts:
        if _port_open(entry[1], entry[2]):
            ok, info = _ssh(entry, "status")
            if ok:
                return entry, info
            if info == "no answer" and entry[0] == "windows":
                # wsl.exe hangs when WSL is wedged, and pc-power's status waits on it:
                # the PC is up, so still offer the WSL buttons
                return entry, STUCK
            return None, f"{NAMES[entry[0]]} answers on port {entry[2]} but: {info}"
    return None, "off"


def _status_view() -> tuple[str, InlineKeyboardMarkup | None]:
    entry, info = find_running()
    if entry is None:
        if info == "not set up":
            return ("💻 /pc isn't set up yet. Once per OS on the PC: Pop!_OS <code>sudo bash pc/install-linux.sh</code>, "
                    "Windows <code>pc\\install-windows.ps1</code> as admin (pc/README.md).", None)
        if info == "off":
            known = ", ".join(NAMES[h[0]] for h in _hosts())
            return (f"💤 The PC is off or asleep (set up: {known}).\nTurn it on; it starts your default OS, "
                    "then /pc can switch it.", InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Check again", callback_data="pc:st")]]))
        return f"⚠️ {html.escape(info)}", InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Check again", callback_data="pc:st")]])
    os_name = entry[0]
    other = "win" if os_name == "linux" else "lin"
    rows = [[InlineKeyboardButton(f"🔁 Reboot into {NAMES['windows' if other == 'win' else 'linux']}",
                                  callback_data=f"pc:ask:{other}")],
            [InlineKeyboardButton("♻️ Restart", callback_data="pc:ask:rst"),
             InlineKeyboardButton("⏻ Shut down", callback_data="pc:ask:off")],
            [InlineKeyboardButton("🔄 Refresh", callback_data="pc:st")]]
    if info == STUCK:
        rows.insert(0, [InlineKeyboardButton("▶️ Start Hermes WSL", callback_data="pc:ask:wslon"),
                        InlineKeyboardButton("♻️ Restart WSL", callback_data="pc:ask:wslrst")])
        return ("💻 The PC is on (<b>🪟 Windows</b>), but its status check hangs: WSL (Hermes) looks stuck.\n"
                "Try ▶️ Start or ♻️ Restart WSL; if that fails too, ♻️ Restart the PC.", InlineKeyboardMarkup(rows))
    if os_name == "windows":
        wsl_running = "; WSL Debian running" in info
        controls = ([InlineKeyboardButton("♻️ Restart WSL", callback_data="pc:ask:wslrst"),
                     InlineKeyboardButton("⏻ Stop WSL", callback_data="pc:ask:wsloff")]
                    if wsl_running else
                    [InlineKeyboardButton("▶️ Start Hermes WSL", callback_data="pc:ask:wslon")])
        rows.insert(1, controls)
    return f"💻 The PC is running <b>{NAMES[os_name]}</b>\n{html.escape(info)}", InlineKeyboardMarkup(rows)


async def _watch_boot(bot, chat_id: int, want: str | None) -> None:
    """After a reboot: tell the owner which OS came up (or that it didn't)."""
    await asyncio.sleep(20)                       # let it actually go down first
    t0 = time.time()
    while time.time() - t0 < BOOT_WAIT:
        entry, info = await asyncio.to_thread(find_running)
        if entry:
            if want and entry[0] != want:
                await bot.send_message(chat_id, f"⚠️ The PC came back in {NAMES[entry[0]]}, not {NAMES[want]}. "
                                                "Its firmware may ignore the one-time boot choice: pick it in the boot menu.")
            else:
                await bot.send_message(chat_id, f"✅ The PC is up: {NAMES[entry[0]]}.")
            return
        await asyncio.sleep(10)
    await bot.send_message(chat_id, f"⚠️ The PC isn't answering {BOOT_WAIT // 60} min after the reboot. /pc to check.")


def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


async def pc_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    msg = await update.message.reply_text("💻 Checking the PC…")
    text, kb = await asyncio.to_thread(_status_view)
    await msg.edit_text(text, parse_mode="HTML", reply_markup=kb)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer()
        return
    parts = q.data.split(":")
    await q.answer()
    if parts[1] == "st":
        await q.edit_message_text("💻 Checking the PC…")
        text, kb = await asyncio.to_thread(_status_view)
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
        return
    if parts[1] == "ask" and parts[2] in ACTIONS:
        _, confirm, _ = ACTIONS[parts[2]]
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Yes", callback_data=f"pc:do:{parts[2]}"),
                                    InlineKeyboardButton("✖️ Cancel", callback_data="pc:st")]])
        await q.edit_message_text(f"💻 {confirm}", reply_markup=kb)
        return
    if parts[1] == "do" and parts[2] in ACTIONS:
        command, _, done = ACTIONS[parts[2]]
        entry, info = await asyncio.to_thread(find_running)
        if entry is None:
            await q.edit_message_text(f"💻 Can't reach the PC ({info}). /pc")
            return
        if command.startswith("wsl-"):
            await q.edit_message_text(f"💻 {done} (can take a few minutes)")
        ok, out = await asyncio.to_thread(_ssh, entry, command, WSL_WAIT if command.startswith("wsl-") else 20)
        if not ok:
            await q.edit_message_text(f"❌ {NAMES[entry[0]]} said: {out}")
            return
        await q.edit_message_text(f"💻 {done}" + (f"\n{out}" if out else ""))
        if command not in {"shutdown", "wsl-start", "wsl-stop", "wsl-restart"}:
            want = {"reboot-linux": "linux", "reboot-windows": "windows"}.get(command, entry[0])
            context.application.create_task(_watch_boot(context.bot, q.message.chat_id, want))


def register(app) -> None:
    app.add_handler(CommandHandler("pc", pc_cmd))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^pc:"))
