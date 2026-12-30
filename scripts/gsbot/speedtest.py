"""
📶 speedtest.py: how fast are the Pi's internet, its VPN, and the link to your devices  (/speedtest)
=====================================================================================================
Nothing here runs on a timer. A test only runs when you ask for it, so the module costs no CPU
the rest of the time.

  /speedtest           🌐 internet test, two ways, one after the other:
                         • 🏠 home line: straight out, the way Plex/Jellyfin reach outside viewers
                           (on the media PC when MEDIA_HOST is set, since that's where they run)
                         • 🛡 through the VPN: from inside gluetun's network (the qBittorrent
                           container), the way downloads go
                       Each: ping, download and upload against Cloudflare's speed test servers
                       (speed.cloudflare.com), with curl: no new program or image to install.
                       Someone watching? It asks first, since a test fills the line for ~20 s.
  /speedtest offsite   ☁️ speedtest.net on the offsite box, with a result link that ends in a number
                       (offsite_speed.py: for forms that refuse speedtest.net/result/c/ links)
  /speedtest device    📱 device test: the bot opens a small web page on the Pi for
                       SPEEDTEST_DEVICE_MINUTES (10). Open the link on a phone, laptop or TV
                       browser at home: it measures Pi → device (what a stream uses), device → Pi
                       and ping, shows the result there and sends it to you here. The page and its
                       port close by themselves afterwards. Nothing is installed.

Reading the results: outside viewers get at most the home line's upload. At home, streams don't
touch the internet at all; a slow device test points at Wi-Fi (or a powerline adapter), not the ISP.

Env (all optional)
  SPEEDTEST_STREAMS        parallel connections per direction (default 4)
  SPEEDTEST_SECONDS        time limit per direction, per path (default 8)
  SPEEDTEST_UP_MB          upload size per connection, MB (default 12)
  SPEEDTEST_PORT           port of the device test page (default 8765)
  SPEEDTEST_HOST           address in the device test link (default: the Pi's LAN IP)
  SPEEDTEST_DEVICE_MINUTES how long the device test page stays open (default 10)
  QBIT_CONTAINER           container on the VPN's network that runs the VPN test (default qbittorrent)
  VPN_CONTAINER            gluetun (default gluetun), for the fallback when that container has no curl

Callback prefix "spd:"
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import queue
import secrets
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import media_host
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(_env(name, str(default)) or default)))
    except ValueError:
        return default


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
STREAMS = _int("SPEEDTEST_STREAMS", 4, 1, 8)
SECONDS = _int("SPEEDTEST_SECONDS", 8, 3, 30)
UP_MB = _int("SPEEDTEST_UP_MB", 12, 1, 50)
DOWN_TOTAL = 250_000_000          # download per path, shared by its connections (slower lines stop at the time limit)
PORT = _int("SPEEDTEST_PORT", 8765, 1024, 65535)
HOST = _env("SPEEDTEST_HOST")
DEVICE_MIN = _int("SPEEDTEST_DEVICE_MINUTES", 10, 1, 60)
QBIT = _env("QBIT_CONTAINER", "qbittorrent") or "qbittorrent"
VPN = _env("VPN_CONTAINER", "gluetun") or "gluetun"
CURL_IMAGE = "curlimages/curl:latest"   # only when QBIT has no curl (linuxserver images do)
UPLOAD_SETTING = float(_env("STREAM_UPLOAD_MBPS", "47") or 47)
URL = "https://speed.cloudflare.com"
BOT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = _env("SPEEDTEST_STATE_FILE", os.path.join(BOT_DIR, "speedtest_state.json"))

# rough bitrates for "what it means": Plex/Jellyfin, typical files
MBPS_1080 = 10
MBPS_4K = 40


# =============================================================
# 🌐 internet test (blocking: runs in a thread)
# =============================================================
def script(streams: int = STREAMS, seconds: int = SECONDS, up_mb: int = UP_MB) -> str:
    """One POSIX sh script (bash on the Pi, busybox in a container) that prints parseable lines:
    `meta {json}`, `ping <dns s> <connect s>`, `down <bytes> <s>`, `up <bytes> <s>`.
    Only numbers from this module go into it."""
    streams, seconds, up_mb = int(streams), int(seconds), int(up_mb)
    t = seconds + 2
    down_each = DOWN_TOTAL // streams
    return (
        f"command -v curl >/dev/null 2>&1 || {{ echo nocurl; exit 0; }}\n"
        f"U={URL}\n"
        f"echo \"meta $(curl -s --max-time 6 \"$U/meta\" | tr -d '\\n')\"\n"
        f"for i in 1 2 3; do curl -s -o /dev/null --max-time 5 "
        f"-w 'ping %{{time_namelookup}} %{{time_connect}}\\n' \"$U/__down?bytes=0\"; done\n"
        f"i=0; while [ $i -lt {streams} ]; do curl -s -o /dev/null --max-time {seconds} "
        f"-w 'down %{{size_download}} %{{time_total}}\\n' \"$U/__down?bytes={down_each}\" & "
        f"i=$((i+1)); done; wait\n"
        f"i=0; while [ $i -lt {streams} ]; do (head -c {up_mb * 1_000_000} /dev/zero | "
        f"curl -s -o /dev/null --max-time {t} -w 'up %{{size_upload}} %{{time_total}}\\n' "
        f"--data-binary @- \"$U/__up\") & i=$((i+1)); done; wait\n"
    )


def parse(out: str) -> dict:
    """curl's lines → {'meta', 'ping_ms', 'down', 'up'} (Mbit/s; None when that part failed)."""
    meta, pings, down, up = None, [], [], []
    for line in (out or "").splitlines():
        kind, _, rest = line.strip().partition(" ")
        try:
            if kind == "meta" and rest.startswith("{"):
                meta = json.loads(rest)
            elif kind == "ping":
                dns, conn = (float(x) for x in rest.split()[:2])
                if conn > dns:
                    pings.append((conn - dns) * 1000)
            elif kind in ("down", "up"):
                size, secs = rest.split()[:2]
                size, secs = float(size), float(secs)
                if size > 0 and secs > 0:
                    (down if kind == "down" else up).append(size * 8 / secs / 1e6)
        except (ValueError, json.JSONDecodeError):
            continue
    # parallel connections run at the same time, so their speeds add up
    return {"meta": meta if isinstance(meta, dict) else None,
            "ping_ms": round(min(pings)) if pings else None,
            "down": round(sum(down), 1) if down else None,
            "up": round(sum(up), 1) if up else None}


def _run(argv: list[str], timeout: int) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, errors="replace")
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "[TIMEOUT]"
    except OSError as e:
        return 127, str(e)


def _limit() -> int:
    return 30 + 3 * (SECONDS + 4)


def test_direct() -> dict:
    """Home line, where Plex/Jellyfin run (the Pi, or the media PC over SSH)."""
    rc, out = media_host.run(script(), timeout=_limit())
    if "nocurl" in out:
        return {"error": f"curl isn't installed on the {media_host.where('plex')}"}
    res = parse(out)
    if res["down"] is None and res["up"] is None:
        res["error"] = "no answer from speed.cloudflare.com" + (" (timed out)" if rc == 124 else "")
    return res


def _local_qbit() -> bool:
    """False when downloads run on the offsite box and the Pi has no qBittorrent."""
    try:
        import torrent2
        return not torrent2.offsite_only()
    except Exception:  # noqa: BLE001
        return True


def _vpn_app() -> str:
    """The container on the VPN's network that runs the VPN test: qBittorrent's, or without one on
    the Pi (offsite box only) the first other app behind the VPN (Jackett). "" = none."""
    if _local_qbit():
        return QBIT
    try:
        import vpn
        return next(iter(vpn._dependents()), "")
    except Exception:  # noqa: BLE001
        return ""


def test_vpn() -> dict:
    """Through the VPN: inside a container that uses gluetun's network (qBittorrent's)."""
    app = _vpn_app()
    dk = media_host.docker_argv(app or VPN)
    rc, out = _run(dk + ["exec", app, "sh", "-c", script()], _limit()) if app else (127, "")
    if "nocurl" in out or rc in (126, 127):
        # no curl in that container: a throwaway curl container on gluetun's network
        dk = media_host.docker_argv(VPN)
        rc, out = _run(dk + ["run", "--rm", "--network", f"container:{VPN}", "--entrypoint", "sh",
                             CURL_IMAGE, "-c", script()], _limit() + 60)
    if rc != 0 and ("No such container" in out or "is not running" in out):
        return {"error": f"{app} or {VPN} isn't running" if app else f"{VPN} isn't running"}
    res = parse(out)
    if res["down"] is None and res["up"] is None:
        res["error"] = "no answer through the VPN" + (" (timed out)" if rc == 124 else "")
    return res


def qbit_now() -> tuple[float, float] | None:
    """qBittorrent's current ↓/↑ in Mbit/s (it shares the line, so it lowers the results)."""
    try:
        import torrent2
        if torrent2.offsite_only():     # the offsite box's traffic isn't on this line
            return None
        _, body = torrent2._get_qbit()._call("/api/v2/transfer/info")
        d = json.loads(body)
        return round(d.get("dl_info_speed", 0) * 8 / 1e6, 1), round(d.get("up_info_speed", 0) * 8 / 1e6, 1)
    except Exception:  # noqa: BLE001 — optional context
        return None


def playing() -> list[dict]:
    """Streams playing now (not paused), from /stream's own lookups."""
    try:
        import streamguard
        found, _ = streamguard._streams()
        return [s for s in found if not s.get("paused")]
    except Exception:  # noqa: BLE001
        return []


# =============================================================
# 🧾 results
# =============================================================
def _num(v) -> str:
    return "?" if v is None else (f"{v:.0f}" if v >= 10 else f"{v:.1f}")


def _where(meta: dict | None) -> str:
    if not meta:
        return ""
    place = ", ".join(x for x in (meta.get("city"), meta.get("country")) if x)
    return " · ".join(x for x in (meta.get("asOrganization"), place) if x)


def _block(title: str, r: dict) -> list[str]:
    if r.get("error"):
        return [f"<b>{title}</b>", f"  ⚠️ {html.escape(r['error'])}"]
    lines = [f"<b>{title}</b>",
             f"  ↓ {_num(r.get('down'))} Mbit/s · ↑ {_num(r.get('up'))} Mbit/s · ping "
             f"{'?' if r.get('ping_ms') is None else r['ping_ms']} ms"]
    w = _where(r.get("meta"))
    if w:
        lines.append(f"  <i>{html.escape(w)}</i>")
    return lines


def render(direct: dict, vpn: dict, qbit: tuple[float, float] | None, when: float) -> str:
    where = media_host.where("plex")
    lines = [f"📶 <b>Speed test</b> · {time.strftime('%H:%M', time.localtime(when))}", ""]
    lines += _block(f"🏠 Home line ({'media PC' if where == 'media PC' else 'Pi'}, no VPN)", direct)
    lines += _block("🛡 Through the VPN (downloads)" if _local_qbit() else "🛡 Through the VPN (searches)", vpn)
    if qbit and (qbit[0] >= 1 or qbit[1] >= 1):
        lines += ["", f"qBittorrent was using ↓ {_num(qbit[0])} ↑ {_num(qbit[1])} Mbit/s at the start, "
                      "so the line itself is that much faster."]
    lines += ["", "<b>What it means</b>"]
    up = direct.get("up")
    if up:
        n1080, n4k = int(up // MBPS_1080), int(up // MBPS_4K)
        lines.append(f"• Viewers outside your home get at most your upload, {_num(up)} Mbit/s: about "
                     f"{n1080} stream{'s' if n1080 != 1 else ''} in 1080p (~{MBPS_1080} each) or "
                     f"{n4k} in 4K (~{MBPS_4K}).")
        if UPLOAD_SETTING and abs(up - UPLOAD_SETTING) / UPLOAD_SETTING > 0.25:
            lines.append(f"• /stream counts on {UPLOAD_SETTING:g} Mbit/s upload. Set "
                         f"<code>STREAM_UPLOAD_MBPS={up:.0f}</code> in the bot's .env so its bar is right.")
    dm, vm = direct.get("meta") or {}, vpn.get("meta") or {}
    if dm.get("clientIp") and dm.get("clientIp") == vm.get("clientIp"):
        lines.append("• ⚠️ The VPN test came out with your home IP: downloads aren't behind the VPN. See /vpn.")
    elif direct.get("down") and vpn.get("down") and vpn["down"] < direct["down"] * 0.5:
        lines.append("• Downloads through the VPN get less than half the line. A closer VPN location "
                     "(/vpn) usually helps.")
    lines.append("• At home, streams don't use the internet at all. Slow at home? Test the device "
                 "with 📱 below.")
    return "\n".join(lines)


def _kb() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton("🔄 Test again", callback_data="spd:run"),
             InlineKeyboardButton("📱 Test a device", callback_data="spd:dev")]]
    if _offsite_ready():
        import offsite_speed
        rows.append([offsite_speed.button()])
    return InlineKeyboardMarkup(rows)


def _offsite_ready() -> bool:
    """☁️ Offsite box link only when the offsite box's SSH login is set up (and the feature is on)."""
    try:
        import offsite_speed
        return offsite_speed._sync() is not None
    except Exception:  # noqa: BLE001
        return False


def _save(entry: dict) -> None:
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(entry, fh)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        print(f"[speedtest] can't save: {e}")


# =============================================================
# 📱 device test: a small web page on the Pi, only while a test is open
# =============================================================
PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Speed to the Pi</title>
<style>body{font-family:system-ui,sans-serif;max-width:28em;margin:2em auto;padding:0 1em;line-height:1.4}
td{padding:.3em .6em}td:last-child{text-align:right;font-weight:600}button{font-size:1em;padding:.5em 1em}</style>
</head><body><h2>&#128246; Speed between this device and the Pi</h2><p id="s">Starting&hellip;</p>
<table><tr><td>Pi &rarr; this device (what a stream uses)</td><td id="d">&ndash;</td></tr>
<tr><td>This device &rarr; Pi</td><td id="u">&ndash;</td></tr>
<tr><td>Ping</td><td id="p">&ndash;</td></tr></table>
<p><button id="b" disabled>Test again</button></p>
<script>
var B=location.pathname.replace(/\\/?$/,'/'),SEC=__SEC__;
function now(){return (window.performance&&performance.now)?performance.now():Date.now()}
function $(i){return document.getElementById(i)}
async function ping(){var a=[];for(var i=0;i<8;i++){var t=now();await fetch(B+'ping?'+Math.random(),{cache:'no-store'});a.push(now()-t)}
 a.sort(function(x,y){return x-y});return a[Math.floor(a.length/2)]}
function wait(ms){return new Promise(function(r){setTimeout(r,ms)})}
async function down(){var bytes=0,t0=now(),end=t0+SEC*1000;
 async function one(){while(now()<end){var r=await fetch(B+'down?mb=25&r='+Math.random(),{cache:'no-store'});
  if(!r.ok){await wait(300);continue}
  if(r.body&&r.body.getReader){var rd=r.body.getReader();for(;;){var x=await rd.read();if(x.done)break;bytes+=x.value.length;
   if(now()>end){try{rd.cancel()}catch(e){}break}}}else{bytes+=(await r.arrayBuffer()).byteLength}}}
 await Promise.all([one(),one(),one()]);if(!bytes)throw 'the Pi is busy, try again in a moment';
 return bytes*8/((now()-t0)/1000)/1e6}
async function up(){var blob=new Blob([new Uint8Array(4194304)]),bytes=0,t0=now(),end=t0+SEC*1000;
 async function one(){while(now()<end){var r=await fetch(B+'up',{method:'POST',body:blob});
  if(r.ok){bytes+=blob.size}else{await wait(300)}}}
 await Promise.all([one(),one(),one()]);if(!bytes)throw 'the Pi is busy, try again in a moment';
 return bytes*8/((now()-t0)/1000)/1e6}
function f(v){return v>=10?v.toFixed(0):v.toFixed(1)}
async function run(){$('b').disabled=true;try{
 $('s').textContent='Measuring ping\\u2026';var p=await ping();$('p').textContent=Math.round(p)+' ms';
 $('s').textContent='Measuring Pi \\u2192 device\\u2026';var d=await down();$('d').textContent=f(d)+' Mbit/s';
 $('s').textContent='Measuring device \\u2192 Pi\\u2026';var u=await up();$('u').textContent=f(u)+' Mbit/s';
 $('s').textContent='Done. The result was also sent to you in Telegram.';
 fetch(B+'result',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({ping:p,down:d,up:u,ua:navigator.userAgent.slice(0,160)})});
}catch(e){$('s').textContent='The test stopped: '+e}$('b').disabled=false}
$('b').onclick=run;run();
</script></body></html>"""

CHUNK = b"\0" * (1 << 20)
MAX_DOWN_MB = 100        # per request
MAX_UP_BYTES = 64 << 20  # per request
MAX_ACTIVE = 6           # transfers at the same time
DOWN_LIMIT_S = SECONDS + 5   # a download stops after this long, even if the device stopped reading


class _Handler(BaseHTTPRequestHandler):
    server_version = "pi-speedtest"
    timeout = 30

    def log_message(self, *args) -> None:  # quiet: no log line per request
        pass

    def _send(self, code: int, body: bytes = b"", ctype: str = "text/plain") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _path(self) -> str | None:
        """The part after /<token>/, or None for anything else (404, no hints)."""
        srv: DeviceServer = self.server.owner   # type: ignore[attr-defined]
        srv.hits += 1
        path = urlsplit(self.path).path
        pre = f"/{srv.token}/"
        if path == pre[:-1]:
            return ""
        return path[len(pre):] if path.startswith(pre) else None

    def do_GET(self) -> None:  # noqa: N802
        srv: DeviceServer = self.server.owner   # type: ignore[attr-defined]
        p = self._path()
        if p == "":
            return self._send(200, PAGE.replace("__SEC__", str(SECONDS)).encode(), "text/html; charset=utf-8")
        if p == "ping":
            return self._send(200, b"ok")
        if p == "down":
            try:
                mb = int(parse_qs(urlsplit(self.path).query).get("mb", ["25"])[0])
            except ValueError:
                mb = 25
            mb = max(1, min(MAX_DOWN_MB, mb))
            if not srv.slots.acquire(blocking=False):
                return self._send(503, b"busy")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(mb << 20))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                deadline = time.monotonic() + DOWN_LIMIT_S
                for _ in range(mb):
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break   # the page's time is up: free the slot, even if it never closes
                    self.connection.settimeout(left)
                    self.wfile.write(CHUNK)
                self.close_connection = True
            except (BrokenPipeError, ConnectionResetError, socket.timeout):
                pass   # the page stops reading when its time is up
            finally:
                srv.slots.release()
            return None
        return self._send(404)

    def do_POST(self) -> None:  # noqa: N802
        srv: DeviceServer = self.server.owner   # type: ignore[attr-defined]
        p = self._path()
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if p == "up":
            if n < 0 or n > MAX_UP_BYTES:
                return self._send(413)
            if not srv.slots.acquire(blocking=False):
                return self._send(503, b"busy")
            got = 0
            try:
                while got < n:
                    b = self.rfile.read(min(1 << 20, n - got))
                    if not b:
                        break
                    got += len(b)
            except (ConnectionResetError, socket.timeout):
                return None
            finally:
                srv.slots.release()
            return self._send(200, json.dumps({"bytes": got}).encode(), "application/json")
        if p == "result":
            if n <= 0 or n > 4096:
                return self._send(413)
            res = clean_result(self.rfile.read(n), self.client_address[0])
            if res is None:
                return self._send(400)
            srv.results.put(res)
            return self._send(204)
        return self._send(404)


def clean_result(raw: bytes, ip: str) -> dict | None:
    """The page's JSON → numbers we trust to print, or None."""
    try:
        d = json.loads(raw)
        out = {k: float(d[k]) for k in ("ping", "down", "up")}
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
    if not (0 <= out["ping"] < 100_000 and all(0 < out[k] < 100_000 for k in ("down", "up"))):
        return None   # a direction that measured nothing is a failed test, not a result
    out["device"] = device_name(str(d.get("ua") or ""))
    out["ip"] = ip
    return out


def device_name(ua: str) -> str:
    u = ua.lower()
    for key, name in (("iphone", "iPhone"), ("ipad", "iPad"), ("android tv", "Android TV"),
                      ("aft", "Fire TV"), ("tizen", "Samsung TV"), ("webos", "LG TV"),
                      ("android", "Android"), ("windows", "Windows PC"), ("macintosh", "Mac"),
                      ("cros", "Chromebook"), ("linux", "Linux PC")):
        if key in u:
            return name
    return "device"


class DeviceServer:
    def __init__(self, port: int = PORT, bind: str = "0.0.0.0") -> None:
        self.token = secrets.token_urlsafe(9)   # 72 random bits: not guessable while the page is open
        self.results: queue.Queue = queue.Queue()
        self.slots = threading.BoundedSemaphore(MAX_ACTIVE)
        self.hits = 0
        self.httpd = ThreadingHTTPServer((bind, port), _Handler)
        self.httpd.daemon_threads = True
        self.httpd.owner = self      # type: ignore[attr-defined]
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 1},
                                       name="speedtest-device", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def lan_ip() -> str:
    """The Pi's address on the home network (the source of its default route)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))   # no packet is sent: this only picks the outgoing address
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def device_text(r: dict) -> str:
    lines = [f"📱 <b>Device test</b> · {html.escape(r['device'])} ({html.escape(r['ip'])})",
             f"  Pi → device ↓ {_num(r['down'])} Mbit/s · device → Pi ↑ {_num(r['up'])} Mbit/s · "
             f"ping {r['ping']:.0f} ms"]
    d = r["down"]
    if d >= MBPS_4K * 1.5:
        lines.append("Enough for 4K at home. If streams still stutter, look at the server's CPU "
                     "(/stream shows ⚠️ converting) rather than the network.")
    elif d >= MBPS_1080 * 1.5:
        lines.append(f"Fine for 1080p, tight for 4K (~{MBPS_4K} Mbit/s). A cable or a spot closer to "
                     "the router would help 4K.")
    else:
        lines.append("Too slow for smooth 1080p. This is the link between the device and the Pi "
                     "(usually Wi-Fi), not your internet.")
    return "\n".join(lines)


# =============================================================
# 🤖 Telegram
# =============================================================
_lock = asyncio.Lock()
_device: dict = {}   # {"srv": DeviceServer, "chat": id, "until": ts, "task": Task}


def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


async def _edit(msg, text: str, kb=None) -> None:
    try:
        await msg.edit_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


async def run_internet(msg) -> None:
    """Edit `msg` with progress, then the results."""
    if _lock.locked():
        await _edit(msg, "📶 A speed test is already running.")
        return
    async with _lock:
        when = time.time()
        qbit = await asyncio.to_thread(qbit_now)
        await _edit(msg, "📶 Testing the home line (about 20 s)…")
        direct = await asyncio.to_thread(test_direct)
        await _edit(msg, "\n".join(_block("🏠 Home line", direct)) + "\n\n📶 Testing through the VPN (about 20 s)…")
        vpn = await asyncio.to_thread(test_vpn)
        _save({"time": when, "direct": direct, "vpn": vpn, "qbit": qbit})
        await _edit(msg, render(direct, vpn, qbit, when), _kb())


async def _start_internet(target_msg, context, force: bool) -> None:
    if not force:
        now = await asyncio.to_thread(playing)
        if now:
            who = "\n".join(f"▶️ {html.escape(s['server'])}"
                            f"{' · ' + html.escape(s['user']) if s.get('user') else ''}: "
                            f"{html.escape(s['title'])} ({'outside' if s.get('remote') else 'home'})"
                            for s in now[:5])
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("▶️ Test anyway", callback_data="spd:force"),
                                        InlineKeyboardButton("✖️ Cancel", callback_data="spd:no")]])
            text = (f"🎬 Someone is watching now:\n{who}\n\nA speed test fills the whole line for about "
                    "40 seconds, so a stream from outside can stutter meanwhile. Test anyway?")
            await target_msg.reply_text(text, parse_mode="HTML", reply_markup=kb)
            return
    msg = await target_msg.reply_text("📶 Starting the speed test…")
    await run_internet(msg)


async def _device_loop(context) -> None:
    srv: DeviceServer = _device["srv"]
    hinted = False
    started = time.time()
    try:
        while time.time() < _device.get("until", 0) and _device.get("srv") is srv:
            await asyncio.sleep(2)
            while True:
                try:
                    r = srv.results.get_nowait()
                except queue.Empty:
                    break
                try:
                    await context.bot.send_message(_device["chat"], device_text(r), parse_mode="HTML")
                except TelegramError as e:
                    print(f"[speedtest] result not sent: {e}")
            if not hinted and srv.hits == 0 and time.time() - started > 120:
                hinted = True
                try:
                    await context.bot.send_message(
                        _device["chat"], f"📱 No device has opened the test page yet. If it doesn't load, the "
                                 f"Pi's firewall may be blocking port {srv.port}. The device has to be "
                                 f"on your home network.")
                except TelegramError:
                    pass
    finally:
        await asyncio.to_thread(srv.stop)
        if _device.get("srv") is srv:
            _device.clear()


async def start_device(target_msg, context) -> None:
    chat_id = target_msg.chat.id
    if _device.get("srv"):
        # already open: keep it open longer, and send its results to the chat that asked last
        _device.update(until=time.time() + DEVICE_MIN * 60, chat=chat_id)
        srv = _device["srv"]
    else:
        try:
            srv = await asyncio.to_thread(DeviceServer)
        except OSError as e:
            await target_msg.reply_text(f"📱 Couldn't open port {PORT} for the test page: {e}. "
                                        "Set SPEEDTEST_PORT to a free port.")
            return
        srv.start()
        _device.update(srv=srv, chat=chat_id, until=time.time() + DEVICE_MIN * 60)
        _device["task"] = context.application.create_task(_device_loop(context))
    host = HOST or await asyncio.to_thread(lan_ip)
    link = f"http://{host}:{srv.port}/{srv.token}/"
    note = (" It measures the Pi, not the media PC where Plex runs." if media_host.remote() else "")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Close the test page", callback_data="spd:stop")]])
    await target_msg.reply_text(
        f"📱 <b>Device test</b>\nOpen this on the phone, laptop or TV browser you watch on, while it's "
        f"on your home Wi-Fi or network:\n{html.escape(link)}\n\nIt takes about 20 seconds and sends "
        f"the result here. The page closes in {DEVICE_MIN} minutes.{note}",
        parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def speedtest_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    args = [a.lower() for a in (context.args or [])]
    if args and args[0] in ("device", "phone", "tv", "lan", "wifi"):
        await start_device(update.effective_message, context)
        return
    if args and args[0] in ("offsite", "sb", "box"):
        import offsite_speed
        await offsite_speed.ask(update.effective_message)
        return
    await _start_internet(update.effective_message, context, force=bool(args and args[0] in ("now", "force")))


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not _is_owner(update):
        await query.answer("Owner only", show_alert=True)
        return
    action = query.data.split(":", 1)[1]
    await query.answer()
    if action == "run":
        await _start_internet(query.message, context, force=False)
    elif action == "force":
        msg = query.message
        await _edit(msg, "📶 Starting the speed test…")
        await run_internet(msg)
    elif action == "no":
        await _edit(query.message, "📶 Speed test cancelled.")
    elif action == "dev":
        await start_device(query.message, context)
    elif action == "stop":
        _device["until"] = 0
        try:
            await query.edit_message_text("📱 Test page closed.")
        except TelegramError:
            pass


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^spd:"))
    app.add_handler(CommandHandler("speedtest", speedtest_cmd))
    print(f"✅ Speed test registered  (/speedtest · on demand only · device page on port {PORT})")
