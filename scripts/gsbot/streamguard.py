"""
Streams: who's watching on Plex / Jellyfin, how, and how much upload it takes.
Keeps the Pi's bandwidth for them while someone watches.
=================================================================================
/stream shows every viewer: user, title, home or outside (device, IP), quality,
original file or conversion, Mbit/s, progress. Plus your upload: outside viewers +
qBittorrent against STREAM_UPLOAD_MBPS, and the Pi's total outgoing traffic.
📡 Live refreshes the message every 10 s for 2 minutes.

Alerts (STREAM_ALERTS): someone starts watching from outside, upload almost full
(buffering likely), an outside stream needs conversion (the Pi can't keep up).

Every STREAM_CHECK_SECONDS the bot asks Plex (and Jellyfin, if configured) how
many videos are playing. While anything plays, qBittorrent is switched to its
"alternative speed limits" (slow mode). STREAM_RELEASE_MINUTES after the last
stream stops, full speed comes back.

⏸ Pause: while anything plays, the containers in STREAM_PAUSE (Kometa, Bazarr by default) are
frozen with `docker pause`: no CPU at all, nothing lost, they carry on where they were. Only
containers the guard froze itself are unfrozen (saved across a bot restart too).

⚡ Boost: while Plex or Jellyfin plays, that container gets the top CPU weight
(STREAM_BOOST_CPU_SHARES) and STREAM_BOOST_RAM_MB of RAM the kernel won't reclaim,
and the background apps (STREAM_BACKGROUND) drop to a low CPU weight with no RAM
guarantee. Same release delay as slow mode; the previous values are saved (also
across a bot restart) and put back. Weights only matter when the CPU is busy.

The guard only undoes what it did itself: if slow mode was already on (you
turned it on in qBittorrent), it leaves it alone.

  /stream    status · pause the guard · force slow mode now

Env (all optional):
  STREAM_PRIORITY         on (default) | off
  STREAM_CHECK_SECONDS    30
  STREAM_RELEASE_MINUTES  5
  STREAM_QBIT_DL_KBPS     4096   slow-mode download limit (KiB/s, 0 = unlimited)
  STREAM_QBIT_UL_KBPS     512    slow-mode upload limit (KiB/s): leaves upload for remote Plex viewers
  STREAM_NOTIFY           off    on = message the owner when slow mode switches on/off
  PLEX_URL / PLEX_TOKEN          already used by /mediacheck
  STREAM_UPLOAD_MBPS      47     your home upload (Mbit/s), for the "upload used" line
  STREAM_ALERTS           remote remote = alert when someone watches from outside · all = every
                                 stream · off. Upload-full / conversion warnings unless off.
  JELLYFIN_URL            default http://127.0.0.1:8096 (checked once JELLYFIN_API_KEY is set)
  JELLYFIN_API_KEY        Jellyfin → Dashboard → API Keys → +
  STREAM_BOOST            on (default) | off
  STREAM_BOOST_CPU_SHARES 4096   CPU weight for the server being watched
  STREAM_BOOST_RAM_MB     1024   RAM guaranteed to it (capped at 75% of its mem_limit)
  STREAM_BG_CPU_SHARES    128    CPU weight for the background apps meanwhile
  STREAM_BACKGROUND       qbittorrent,kometa,sonarr,radarr,bazarr,jackett,flaresolverr
  STREAM_PAUSE            kometa,bazarr   containers frozen (docker pause) while something plays,
                                 unfrozen STREAM_RELEASE_MINUTES after it stops. "off" or empty = none.
                                 Add sonarr,radarr for more CPU; their imports and the bot's
                                 Sonarr/Radarr screens then wait until the stream ends.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import statefile
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001 — the history is optional, alerts are not
    _alert_log = None


try:
    import hermes as _hermes      # lets Hermes jump in on this module's alerts (/alerts → 🤖 Hermes …)
except Exception:  # noqa: BLE001
    _hermes = None


def _env(name: str, default: str = "") -> str:
    v = os.environ.get(name, default)
    return v.strip() if isinstance(v, str) else v


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)) or default)
    except ValueError:
        return default


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
ENABLED = _env("STREAM_PRIORITY", "on").lower() not in ("off", "0", "false", "no")
INTERVAL = max(10, _int("STREAM_CHECK_SECONDS", 30))
RELEASE_S = max(0, _int("STREAM_RELEASE_MINUTES", 5)) * 60
DL_KBPS = max(0, _int("STREAM_QBIT_DL_KBPS", 4096))
UL_KBPS = max(0, _int("STREAM_QBIT_UL_KBPS", 512))
NOTIFY = _env("STREAM_NOTIFY", "off").lower() in ("on", "1", "true", "yes")
PLEX_URL = _env("PLEX_URL", "http://127.0.0.1:32400").rstrip("/")
PLEX_TOKEN = _env("PLEX_TOKEN", "")
JF_URL = (_env("JELLYFIN_URL", "") or "http://127.0.0.1:8096").rstrip("/")
JF_KEY = _env("JELLYFIN_API_KEY", "")
UPLOAD_MBPS = max(1.0, float(_env("STREAM_UPLOAD_MBPS", "47") or 47))
ALERTS = (_env("STREAM_ALERTS", "remote") or "remote").lower()
SATURATION = 0.85          # share of upload that counts as "almost full"
ALERT_REPEAT_S = 30 * 60   # same warning at most every 30 min
STATE_FILE = _env("STREAM_STATE_FILE",
                  os.path.join(os.path.dirname(os.path.abspath(__file__)), "stream_state.json"))

# in-memory + persisted (so a bot restart mid-stream still restores full speed)
_state = {"paused": False, "forced": False, "we_set": False, "last_seen": 0.0,
          "streams": [], "error": "", "seen": None, "warned": {}, "net": None,
          "out_mbps": None, "qbit_up_mbps": None, "checked": 0.0}


def _load() -> None:
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            _state.update({k: v for k, v in json.load(fh).items()
                           if k in ("paused", "we_set", "last_seen", "boost_saved", "frozen")})
    except (OSError, ValueError):
        pass
    # a saved null (or junk) must not reach the code that appends to / looks up in these
    if not isinstance(_state.get("frozen"), list):
        _state["frozen"] = []
    if not isinstance(_state.get("boost_saved"), dict):
        _state["boost_saved"] = {}


def _save() -> None:
    try:     # only when it changed: most rounds nobody is watching
        statefile.write_json(STATE_FILE, {k: _state.get(k) for k in ("paused", "we_set", "last_seen",
                                                                     "boost_saved", "frozen")})
    except OSError as e:
        print(f"[stream] can't save state: {e}")


# =============================================================
# who is watching (blocking — call via asyncio.to_thread)
# =============================================================
def _is_private(ip: str) -> bool:
    import ipaddress
    try:
        a = ipaddress.ip_address((ip or "").split("%")[0])
        return a.is_private or a.is_loopback or a.is_link_local
    except ValueError:
        return False


def _res(height) -> str:
    try:
        h = int(height or 0)
    except (TypeError, ValueError):
        return ""
    return "4K" if h >= 1500 else "1080p" if h >= 900 else "720p" if h >= 600 else f"{h}p" if h else ""


def _plex_streams() -> list[dict]:
    if not PLEX_TOKEN:
        return []
    q = urllib.parse.urlencode({"X-Plex-Token": PLEX_TOKEN})
    with urllib.request.urlopen(f"{PLEX_URL}/status/sessions?{q}", timeout=10) as r:
        root = ET.fromstring(r.read())
    out = []
    for v in root.findall("Video"):  # music (Track) is too light to matter
        title = v.get("grandparentTitle") or v.get("title") or "?"
        if v.get("type") == "episode" and v.get("parentIndex") and v.get("index"):
            title += f" S{int(v.get('parentIndex')):02d}E{int(v.get('index')):02d}"
        user = next((u.get("title") for u in v.iter("User")), "")
        player = v.find("Player")
        p = player.attrib if player is not None else {}
        sess = v.find("Session")
        se = sess.attrib if sess is not None else {}
        media = v.find("Media")
        me = media.attrib if media is not None else {}
        tc = v.find("TranscodeSession")
        mode = "direct"
        if tc is not None:
            mode = "convert" if tc.get("videoDecision") == "transcode" else "remux"
        ip = p.get("remotePublicAddress") or p.get("address") or ""
        remote = se.get("location") == "wan" if se.get("location") else (p.get("local") == "0")
        kbps = se.get("bandwidth") or me.get("bitrate") or ""
        try:
            prog = int(int(v.get("viewOffset") or 0) * 100 / max(1, int(v.get("duration") or 0)))
        except ValueError:
            prog = None
        out.append({"server": "Plex", "id": "plex:" + (se.get("id") or v.get("sessionKey") or title),
                    "user": user, "title": title, "device": p.get("title") or p.get("product") or "",
                    "ip": ip, "remote": bool(remote), "paused": p.get("state") == "paused",
                    "mode": mode, "quality": (me.get("videoResolution") or "").replace("4k", "4K")
                    .replace("1080", "1080p").replace("720", "720p"),
                    "mbps": round(int(kbps) / 1000, 1) if str(kbps).isdigit() else None,
                    "progress": prog})
    return out


def _jellyfin_streams() -> list[dict]:
    if not (JF_URL and JF_KEY):
        return []
    # Jellyfin 12 only accepts the Authorization header (X-Emby-Token and
    # ?api_key= answer 401), older versions accept both.
    req = urllib.request.Request(f"{JF_URL}/Sessions?activeWithinSeconds=120",
                                 headers={"Authorization": f'MediaBrowser Token="{JF_KEY}"'})
    with urllib.request.urlopen(req, timeout=10) as r:
        sessions = json.loads(r.read())
    out = []
    for s in sessions:
        item = s.get("NowPlayingItem") or {}
        if not (item.get("MediaType") == "Video" or item.get("Type") in ("Movie", "Episode", "Video")):
            continue
        title = item.get("SeriesName") or item.get("Name") or "?"
        if item.get("Type") == "Episode" and item.get("ParentIndexNumber") and item.get("IndexNumber"):
            title += f" S{int(item['ParentIndexNumber']):02d}E{int(item['IndexNumber']):02d}"
        ps = s.get("PlayState") or {}
        tc = s.get("TranscodingInfo") or {}
        method = ps.get("PlayMethod") or ""
        mode = "direct"
        if method == "Transcode":
            mode = "remux" if tc.get("IsVideoDirect") else "convert"
        elif method == "DirectStream":
            mode = "remux"
        video = next((m for m in item.get("MediaStreams") or [] if m.get("Type") == "Video"), {})
        bps = tc.get("Bitrate") or item.get("Bitrate") or video.get("BitRate")
        ip = s.get("RemoteEndPoint") or ""
        try:
            prog = int((ps.get("PositionTicks") or 0) * 100 / max(1, item.get("RunTimeTicks") or 0))
        except (TypeError, ValueError):
            prog = None
        out.append({"server": "Jellyfin", "id": "jf:" + str(s.get("Id") or title),
                    "user": s.get("UserName") or "", "title": title,
                    "device": " · ".join(x for x in (s.get("Client"), s.get("DeviceName")) if x),
                    "ip": ip, "remote": bool(ip) and not _is_private(ip), "paused": bool(ps.get("IsPaused")),
                    "mode": mode, "quality": _res(tc.get("Height") or video.get("Height")),
                    "mbps": round(bps / 1e6, 1) if isinstance(bps, (int, float)) and bps else None,
                    "progress": prog})
    return out


def _streams() -> tuple[list[dict], str]:
    found, errs = [], []
    for name, fn in (("Plex", _plex_streams), ("Jellyfin", _jellyfin_streams)):
        try:
            found += fn()
        except Exception as e:
            errs.append(f"{name}: {type(e).__name__}: {str(e)[:80]}")
    return found, "; ".join(errs)


# =============================================================
# 📶 traffic (blocking)
# =============================================================
def _default_iface() -> str:
    try:
        with open("/proc/net/route") as fh:
            for line in fh.readlines()[1:]:
                f = line.split()
                if len(f) > 2 and f[1] == "00000000":
                    return f[0]
    except OSError:
        pass
    return ""


def _tx_bytes(iface: str) -> int | None:
    try:
        with open("/proc/net/dev") as fh:
            for line in fh:
                if line.strip().startswith(iface + ":"):
                    return int(line.split(":", 1)[1].split()[8])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _measure_out() -> None:
    """Pi's total outgoing Mbit/s since the last check (LAN + internet)."""
    iface = _default_iface()
    tx = _tx_bytes(iface) if iface else None
    now = time.time()
    prev = _state.get("net")
    if tx is not None and prev and prev[0] == iface and now > prev[2] and tx >= prev[1]:
        _state["out_mbps"] = round((tx - prev[1]) * 8 / (now - prev[2]) / 1e6, 1)
    if tx is not None:
        _state["net"] = (iface, tx, now)


def _local_qbit() -> bool:
    """False when downloads run on the offsite box and the Pi has no qBittorrent: then nothing here
    shares the home line with the viewers, so there is no slow mode and no line about it."""
    try:
        import torrent2
        return not torrent2.offsite_only()
    except Exception:  # noqa: BLE001
        return True


def _qbit_up_mbps() -> float | None:
    if not _local_qbit():
        return None
    try:
        _, body = _qbit()._call("/api/v2/transfer/info")
        return round(json.loads(body).get("up_info_speed", 0) * 8 / 1e6, 1)
    except Exception:
        return None


# =============================================================
# qBittorrent slow mode (blocking)
# =============================================================
def _qbit():
    import torrent2
    return torrent2._get_qbit()


def _slow_mode_on() -> bool:
    _, body = _qbit()._call("/api/v2/transfer/speedLimitsMode")
    return body.strip() == b"1"


def _set_slow_mode(on: bool) -> None:
    q = _qbit()
    if on:
        q._call("/api/v2/app/setPreferences", {"json": json.dumps(
            {"alt_dl_limit": DL_KBPS * 1024, "alt_up_limit": UL_KBPS * 1024})})
    if _slow_mode_on() != on:
        q._call("/api/v2/transfer/toggleSpeedLimitsMode", {})


# =============================================================
# ⚡ CPU + RAM boost for the server being watched (blocking)
# =============================================================
# While Plex or Jellyfin plays, that container gets the top CPU weight and a RAM
# guarantee (cgroup memory.low via --memory-reservation: the kernel reclaims other
# containers' memory first), and the background apps drop to a low CPU weight with
# no RAM guarantee. The values from before are saved and put back afterwards.
BOOST = _env("STREAM_BOOST", "on").lower() not in ("off", "0", "false", "no")
DOCKER = _env("DOCKER_BIN", "docker") or "docker"
SERVER_CONTAINERS = {"Plex": _env("PLEX_CONTAINER", "plex") or "plex",
                     "Jellyfin": _env("JELLYFIN_CONTAINER", "jellyfin") or "jellyfin"}
BOOST_SHARES = max(2, _int("STREAM_BOOST_CPU_SHARES", 4096))
BOOST_RAM = max(0, _int("STREAM_BOOST_RAM_MB", 1024)) * 2**20
BG_SHARES = max(2, _int("STREAM_BG_CPU_SHARES", 128))
MIN_RES = 6 * 2**20   # docker update ignores --memory-reservation 0 ("unchanged"); 6 MiB ≈ no guarantee
BACKGROUND = [c.strip() for c in _env(
    "STREAM_BACKGROUND", "qbittorrent,kometa,sonarr,radarr,bazarr,jackett,flaresolverr").split(",") if c.strip()]


_UNKNOWN = "unknown"


def _docker(*args: str) -> tuple[int, str]:
    import subprocess
    try:
        import media_host   # the media PC when MEDIA_HOST is set (every container here is a media one)
        cmd = media_host.docker_argv(media=True) if DOCKER == "docker" else [DOCKER]
        p = subprocess.run([*cmd, *args], capture_output=True, text=True, timeout=30)
        return p.returncode, (p.stdout or p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def _limits(name: str) -> dict | str | None:
    """None if the container doesn't exist, _UNKNOWN if docker couldn't tell (SSH drop etc.)."""
    rc, out = _docker("inspect", name, "--format",
                      "{{.State.Running}} {{.HostConfig.CpuShares}} {{.HostConfig.MemoryReservation}} {{.HostConfig.Memory}}")
    if rc != 0:
        return None if "no such" in out.lower() else _UNKNOWN
    running, shares, res, mem = (out.split() + ["0"] * 4)[:4]
    return {"running": running == "true", "shares": int(shares or 0), "res": int(res or 0), "mem": int(mem or 0)}


def _apply(name: str, shares: int, res: int | None) -> bool:
    args = ["update", "--cpu-shares", str(shares)]
    if res is not None:
        args += ["--memory-reservation", str(res)]
    rc, out = _docker(*args, name)
    if rc != 0:
        print(f"[stream] boost: docker update {name} failed: {out[:160]}")
    return rc == 0


def _boost_on(servers: set[str]) -> list[str]:
    """Boost the watched servers, lower the background. Returns containers changed."""
    saved = _state.setdefault("boost_saved", {})
    changed = []
    for server in servers:
        name = SERVER_CONTAINERS.get(server)
        cur = _limits(name) if name else None
        if not isinstance(cur, dict) or not cur["running"]:
            continue
        saved.setdefault(name, {"shares": cur["shares"], "res": cur["res"]})
        res = BOOST_RAM
        if cur["mem"]:
            res = min(res, int(cur["mem"] * 0.75))   # reservation must stay under the hard limit
        if (cur["shares"] != BOOST_SHARES or cur["res"] != res) and _apply(name, BOOST_SHARES, res):
            changed.append(name)
    for name in BACKGROUND:
        cur = _limits(name)
        if not isinstance(cur, dict) or not cur["running"]:
            continue
        saved.setdefault(name, {"shares": cur["shares"], "res": cur["res"]})
        if (cur["shares"] != BG_SHARES or cur["res"] > MIN_RES) and _apply(name, BG_SHARES, MIN_RES):
            changed.append(name)
    return changed


def _boost_off() -> list[str]:
    """Put back exactly what was there before the boost."""
    saved = _state.get("boost_saved") or {}
    restored = []
    for name, v in list(saved.items()):
        cur = _limits(name)
        if cur is None:                 # container gone (recreated by an update): it has compose values
            saved.pop(name, None)
            continue
        if cur == _UNKNOWN:             # can't see it right now: keep the saved values, next round tries again
            continue
        res = max(MIN_RES, int(v.get("res") or 0))
        if cur["mem"] and res >= cur["mem"]:
            res = MIN_RES
        if _apply(name, int(v.get("shares") or 1024), res):
            saved.pop(name, None)
            restored.append(name)
    return restored


# =============================================================
# ⏸ freeze background containers while something plays (blocking)
# =============================================================
_pause_env = _env("STREAM_PAUSE", "kometa,bazarr")
PAUSE = [] if _pause_env.lower() in ("off", "none", "0", "no") else \
    [c.strip() for c in _pause_env.split(",") if c.strip()]


def _run_state(name: str) -> tuple[bool, bool] | str | None:
    """(running, paused) of a container, None if it doesn't exist, _UNKNOWN if docker
    couldn't tell (daemon hiccup, SSH drop): then nothing is assumed about it."""
    rc, out = _docker("inspect", name, "--format", "{{.State.Running}} {{.State.Paused}}")
    if rc != 0:
        return None if "no such" in out.lower() else _UNKNOWN
    running, paused = (out.split() + ["false"] * 2)[:2]
    return running == "true", paused == "true"


try:
    from media_host import CONTAINER_LOCK as _CLOCK   # shared with the scheduler's start/stop
except Exception:  # noqa: BLE001
    import threading
    _CLOCK = threading.Lock()


def _freeze_on() -> list[str]:
    with _CLOCK:     # the scheduler can't stop/start a container between our check and the pause
        return _freeze_on_locked()


def _freeze_off() -> list[str]:
    with _CLOCK:
        return _freeze_off_locked()


def _freeze_on_locked() -> list[str]:
    """Pause the STREAM_PAUSE containers that run now. Ones already paused (by you or anyone
    else) aren't ours: they're left alone and never unpaused by the guard."""
    frozen = _state.get("frozen") or []     # never setdefault: a saved "frozen": null would stay None
    _state["frozen"] = frozen
    done = []
    for name in PAUSE:
        st = _run_state(name)
        if not isinstance(st, tuple) or not st[0] or st[1]:
            continue
        # running and not paused: never paused yet, or ours but restarted/recreated meanwhile
        rc, out = _docker("pause", name)
        if rc == 0:
            if name not in frozen:
                frozen.append(name)
            done.append(name)
        else:
            print(f"[stream] pause {name} failed: {out[:160]}")
    return done


def _freeze_off_locked() -> list[str]:
    """Unpause exactly the containers the guard paused."""
    frozen = _state.get("frozen") or []
    done = []
    for name in list(frozen):
        st = _run_state(name)
        if st == _UNKNOWN:
            continue              # can't see it right now: keep it, next round tries again
        if st and st[1]:
            rc, out = _docker("unpause", name)
            if rc != 0:
                print(f"[stream] unpause {name} failed: {out[:160]}")
                continue          # keep it in the list: next round tries again
            done.append(name)
        frozen.remove(name)       # unpaused, or gone / restarted / stopped meanwhile
    return done


# =============================================================
# the job
# =============================================================
async def _notify(context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    if NOTIFY and OWNER_ID:
        if _alert_log:
            _alert_log.note('stream', text)
        try:
            await context.bot.send_message(OWNER_ID, text)
        except TelegramError as e:
            print(f"[stream] notify failed: {e}")


def _line(st: dict) -> str:
    """One viewer, one line: '▶️ Jellyfin · Wife: Dune (outside, iPhone · 1080p · original · 12 Mbit/s · 40%)'."""
    bits = ["outside" if st["remote"] else "home"]
    if st.get("device"):
        bits.append(st["device"])
    if st.get("quality"):
        bits.append(st["quality"])
    bits.append({"direct": "original", "remux": "repackaged", "convert": "⚠️ converting"}.get(st["mode"], st["mode"]))
    if st.get("mbps"):
        bits.append(f"{st['mbps']:g} Mbit/s")
    if st.get("progress") is not None:
        bits.append(f"{st['progress']}%")
    who = f" · {st['user']}" if st.get("user") else ""
    return f"{'⏸' if st.get('paused') else '▶️'} {st['server']}{who}: {st['title']} ({', '.join(bits)})"


def _upload_used(streams: list[dict]) -> float:
    """Internet upload in use: outside viewers + qBittorrent (home viewers stay on the LAN)."""
    return sum(st.get("mbps") or 0 for st in streams if st["remote"] and not st.get("paused")) \
        + (_state.get("qbit_up_mbps") or 0)


async def _warn_once(context, key: str, text: str) -> None:
    last = _state["warned"].get(key, 0)
    if time.time() - last > ALERT_REPEAT_S:
        _state["warned"][key] = time.time()
        facts = "Stream monitor (Plex/Jellyfin) warns:\n" + text
        if ALERTS != "off" and _hermes and await _hermes.take_over(
                context.application, "hermes_stream", facts, f"stream:{key}", text, None, None):
            return
        await _alert(context, text)
        if _hermes:
            _hermes.notify_problem(context.application, "hermes_stream", facts, key=f"stream:{key}")


async def _alert(context, text: str) -> None:
    if ALERTS != "off" and OWNER_ID:
        if _alert_log:
            _alert_log.note('stream', text)
        try:
            await context.bot.send_message(OWNER_ID, text)
        except TelegramError as e:
            print(f"[stream] alert failed: {e}")


async def _watch_alerts(context, streams: list[dict], err: str = "") -> None:
    ids = {st["id"] for st in streams}
    first = _state["seen"] is None        # after a restart: learn what's playing, don't announce it
    seen = _state["seen"] or set()
    # set before any await, so an overlapping tick (📡 Live, a button) doesn't announce the same stream;
    # a failed Plex/Jellyfin read keeps who was watching, or the next good read announces them again
    if not err:
        _state["seen"] = ids
        for key in [k for k in _state["warned"] if k.startswith("convert:") and k[8:] not in ids]:
            _state["warned"].pop(key, None)
    elif not first:
        _state["seen"] = seen | ids
    if not first:
        for st in streams:
            if st["id"] in seen:
                continue
            if ALERTS == "all" or (ALERTS == "remote" and st["remote"]):
                await _alert(context, "🎬 " + _line(st))
    for st in streams:
        if st["remote"] and st["mode"] == "convert" and not st.get("paused"):
            await _warn_once(context, "convert:" + st["id"],
                             f"⚠️ {st['server']} is converting video for {st.get('user') or 'a viewer'} outside "
                             f"({st['title']}). The Pi 4 can't keep up, so expect stutter: pick the original "
                             "quality in the app, or turn off transcoding for that user.")
    used = _upload_used(streams)
    if any(st["remote"] for st in streams) and used >= UPLOAD_MBPS * SATURATION:
        detail = (f"(outside viewers + qBittorrent {_state.get('qbit_up_mbps') or 0:g}). "
                  "Buffering is likely; /stream → 🐢 Slow now frees qBittorrent's share."
                  if _local_qbit() else "(outside viewers). Buffering is likely.")
        await _warn_once(context, "upload",
                         f"📶 Upload almost full: {used:.0f} of {UPLOAD_MBPS:.0f} Mbit/s " + detail)


async def _tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    streams, err = await asyncio.to_thread(_streams)
    _state["streams"], _state["error"] = streams, err
    _state["checked"] = time.time()
    await asyncio.to_thread(_measure_out)
    _state["qbit_up_mbps"] = await asyncio.to_thread(_qbit_up_mbps)
    try:
        await _watch_alerts(context, streams, err)
    except Exception as e:
        print(f"[stream] alerts: {e}")
    now = time.time()
    if streams:
        _state["last_seen"] = now
    want_slow = _state["forced"] or (ENABLED and
        not _state["paused"] and bool(streams or (_state["we_set"] and now - _state["last_seen"] < RELEASE_S)))
    try:
        if not _local_qbit():           # nothing on the Pi to slow down
            on = want_slow = False
        else:
            on = await asyncio.to_thread(_slow_mode_on)
        if want_slow and not on:
            await asyncio.to_thread(_set_slow_mode, True)
            _state["we_set"] = True
            print(f"[stream] slow mode ON for qBittorrent ({', '.join(st['title'] for st in streams) or 'forced'})")
            await _notify(context, "🎬 Someone is watching: qBittorrent slowed down.")
        elif not want_slow and on and _state["we_set"]:
            await asyncio.to_thread(_set_slow_mode, False)
            _state["we_set"] = False
            print("[stream] slow mode OFF, back to full speed")
            await _notify(context, "⏩ Nobody watching: qBittorrent back to full speed.")
        elif not on and _state["we_set"]:
            _state["we_set"] = False  # someone turned it off by hand: don't fight them
    except Exception as e:
        _state["error"] = (_state["error"] + "; " if _state["error"] else "") + f"qBittorrent: {e}"[:160]
    try:
        await _boost_tick(streams, now)
    except Exception as e:
        print(f"[stream] boost: {e}")
    try:
        await _freeze_tick(streams, now)
    except Exception as e:
        print(f"[stream] pause: {e}")
    _save()


BOOST_RECHECK_S = 300   # while a stream goes on, re-check the weights this often, not every tick
_boost_seen: dict = {"servers": None, "at": 0.0}


async def _boost_tick(streams: list[dict], now: float) -> None:
    keep = BOOST and ENABLED and not _state["paused"] and (
        bool(streams) or (bool(_state.get("boost_saved")) and now - _state["last_seen"] < RELEASE_S))
    if keep and streams:
        # _boost_on inspects ~9 containers (docker CLI each): do it when the stream starts or
        # moves to the other server, then every 5 min (a recreated container lost its weights)
        servers = {st["server"] for st in streams}
        if servers != _boost_seen["servers"] or now - _boost_seen["at"] >= BOOST_RECHECK_S:
            changed = await asyncio.to_thread(_boost_on, servers)
            _boost_seen.update(servers=servers, at=now)
            if changed:
                print(f"[stream] boost ON: {', '.join(changed)}")
    elif not keep and _state.get("boost_saved"):
        _boost_seen.update(servers=None, at=0.0)
        restored = await asyncio.to_thread(_boost_off)
        if restored:
            print(f"[stream] boost OFF, restored: {', '.join(restored)}")


_freeze_seen: dict = {"at": 0.0}


async def _freeze_tick(streams: list[dict], now: float) -> None:
    keep = bool(PAUSE) and ENABLED and not _state["paused"] and (
        bool(streams) or (bool(_state.get("frozen")) and now - _state["last_seen"] < RELEASE_S))
    if keep and streams:
        # when the stream starts, then every 5 min: catches a container that started or was
        # restarted (which unpauses it) mid-stream, without docker calls on every tick
        if now - _freeze_seen["at"] >= BOOST_RECHECK_S:
            _freeze_seen["at"] = now
            done = await asyncio.to_thread(_freeze_on)
            if done:
                print(f"[stream] paused while streaming: {', '.join(done)}")
    elif not keep:
        _freeze_seen["at"] = 0.0           # the next stream checks at once
        if _state.get("frozen"):
            done = await asyncio.to_thread(_freeze_off)
            if done:
                print(f"[stream] unpaused: {', '.join(done)}")


async def stream_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await _tick(context)
    except Exception as e:
        print(f"[stream] job error: {e}")


# =============================================================
# /stream
# =============================================================
def _bar(used: float, total: float, width: int = 10) -> str:
    n = max(0, min(width, round(used / total * width))) if total else 0
    return "▰" * n + "▱" * (width - n)


def _render(live_left: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    streams = _state["streams"]
    remote = [st for st in streams if st["remote"]]
    lines = [f"🎬 Streams · {time.strftime('%H:%M:%S', time.localtime(_state['checked'] or time.time()))}", ""]
    if streams:
        lines.append(f"{len(streams)} watching ({len(remote)} outside, {len(streams) - len(remote)} at home):")
        lines += ["  " + _line(st) for st in streams]
    else:
        lines.append("Nobody is watching right now.")

    used = _upload_used(streams)
    lines += ["", f"📶 Internet upload: {used:.1f} of {UPLOAD_MBPS:.0f} Mbit/s  {_bar(used, UPLOAD_MBPS)}"]
    parts = []
    if remote:
        parts.append(f"outside viewers {sum(st.get('mbps') or 0 for st in remote if not st.get('paused')):.1f}")
    if _state.get("qbit_up_mbps") is not None:
        parts.append(f"qBittorrent {_state['qbit_up_mbps']:.1f}")
    if parts:
        lines.append("   " + " + ".join(parts))
    if _state.get("out_mbps") is not None:
        lines.append(f"   Pi sends {_state['out_mbps']:.1f} Mbit/s in total (home viewers included)")
    local = _local_qbit()
    if remote and used >= UPLOAD_MBPS * SATURATION:
        lines.append("   ⚠️ almost full: buffering likely"
                     + (" (🐢 Slow now frees qBittorrent's share)" if local else ""))

    lines.append("")
    if not local:
        if _state["paused"]:
            lines.append("⏸ Paused: nothing is boosted or paused while you watch.")
    elif not ENABLED:
        lines.append("qBittorrent slow-down: off (STREAM_PRIORITY=off).")
    elif _state["paused"]:
        lines.append("⏸ Slow-down paused: qBittorrent runs at full speed even while you watch.")
    elif _state["forced"]:
        lines.append("🐢 Slow mode forced on until you tap Auto.")
    else:
        lines.append(f"Auto: qBittorrent slows to {DL_KBPS} KiB/s down, {UL_KBPS} KiB/s up while "
                     f"something plays, full speed {RELEASE_S // 60} min after it stops.")
    if local:
        lines.append("qBittorrent: " + ("🐢 slow mode" if _state.get("slow") else "⏩ full speed"))
    boosted = [n for n in (_state.get("boost_saved") or {}) if n in SERVER_CONTAINERS.values()]
    if not BOOST:
        lines.append("⚡ CPU/RAM boost: off (STREAM_BOOST=off)")
    elif boosted:
        lines.append(f"⚡ Boosted: {', '.join(boosted)} (top CPU, {BOOST_RAM // 2**20} MB RAM kept for it); "
                     "background apps on low priority")
    else:
        lines.append("⚡ CPU/RAM boost: ready, turns on while someone watches")
    frozen = _state.get("frozen") or []
    if not PAUSE:
        lines.append("⏸ Pausing background apps: off (STREAM_PAUSE=off)")
    elif frozen:
        lines.append(f"⏸ Paused while you watch: {', '.join(frozen)}")
    else:
        lines.append(f"⏸ Ready to pause while someone watches: {', '.join(PAUSE)}")
    lines.append("Watching: Plex" + ("" if PLEX_TOKEN else " (needs PLEX_TOKEN)") +
                 (" + Jellyfin" if JF_KEY else " · Jellyfin needs JELLYFIN_API_KEY in .env") +
                 f" · alerts: {ALERTS}")
    if _state["error"]:
        lines.append(f"⚠️ {_state['error']}")
    if live_left:
        lines.append(f"📡 live: updates every 10 s ({live_left} more)")
    rows = [[InlineKeyboardButton("▶️ Auto" if (_state["paused"] or _state["forced"]) else "⏸ Pause",
                                  callback_data="sg:auto" if (_state["paused"] or _state["forced"]) else "sg:pause"),
             InlineKeyboardButton("🐢 Slow now", callback_data="sg:force")][:2 if local else 1],
            [InlineKeyboardButton("🔄 Refresh", callback_data="sg:ref"),
             InlineKeyboardButton("📡 Live 2 min", callback_data="sg:live")]]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


async def _refresh(context) -> None:
    await _tick(context)
    try:
        _state["slow"] = await asyncio.to_thread(_slow_mode_on) if _local_qbit() else None
    except Exception:
        _state["slow"] = None


async def stream_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    await _refresh(context)
    text, kb = _render()
    await update.effective_message.reply_text(text, reply_markup=kb)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not _is_owner(update):
        await query.answer("Owner only", show_alert=True)
        return
    action = query.data.split(":", 1)[1]
    if action == "live":
        key = (query.message.chat.id, query.message.message_id)
        if key in _live:
            await query.answer("Already live")
            return
        await query.answer("Live for 2 minutes")
        _live.add(key)
        context.application.create_task(_live_loop(context, query, key))
        return
    if action == "pause":
        _state.update(paused=True, forced=False)
    elif action == "auto":
        _state.update(paused=False, forced=False)
    elif action == "force" and _local_qbit():
        _state.update(paused=False, forced=True)
    await query.answer()
    await _refresh(context)
    text, kb = _render()
    try:
        await query.edit_message_text(text, reply_markup=kb)
    except BadRequest:
        pass  # message unchanged


_live: set = set()
LIVE_STEPS, LIVE_EVERY = 12, 10


async def _live_loop(context, query, key) -> None:
    try:
        for left in range(LIVE_STEPS - 1, -1, -1):
            await _refresh(context)
            text, kb = _render(live_left=left)
            try:
                await query.edit_message_text(text, reply_markup=kb)
            except BadRequest as e:
                if "not modified" not in str(e).lower():
                    break
            except TelegramError:
                break
            if left:
                await asyncio.sleep(LIVE_EVERY)
    finally:
        _live.discard(key)


def register(app) -> None:
    _load()
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^sg:"))
    app.add_handler(CommandHandler("stream", stream_cmd))
    if app.job_queue:   # always: monitoring + alerts; the slow-down itself follows STREAM_PRIORITY
        app.job_queue.run_repeating(stream_job, interval=INTERVAL, first=20, name="streamguard")
    print(f"✅ Streams registered  (/stream · every {INTERVAL}s · slow-down {'on' if ENABLED else 'off'} · alerts {ALERTS} · "
          f"slow mode {DL_KBPS}/{UL_KBPS} KiB/s · Plex{'' if PLEX_TOKEN else ' (needs PLEX_TOKEN)'}"
          f"{' + Jellyfin' if JF_KEY else ''})")
