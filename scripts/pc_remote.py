#!/usr/bin/env python3
"""pc_remote.py: a small LAN-only job service on the Pi that the handheld (or any phone browser on
the home network) uses to run fixed jobs on the PC: wake it, check it, sleep, lock, update,
start Apollo for game night, restart, shut down or boot the other OS.

  GET  /                  a phone-friendly page with the same buttons (asks for the token once)
  GET  /api/state         {"pc": name, "os": "windows"|"linux"|"off"} from a quick port check
  GET  /api/jobs          the job list: id, label, whether it needs "confirm": true
  POST /api/run           {"job": "<id>", "confirm": true?}  ->  {"id": "<run id>"}
  GET  /api/runs/<id>     {"state": "running"|"ok"|"failed", "message": "...", "log": [...]}
  POST /api/saves/upload  one game save from the handheld (headers X-Save-Path, X-Device; body = the
                          file)  ->  {"stored": "new"|"updated"|"same"}   (scripts/handheld_saves.py)
  POST /api/saves/done    {"new": n, "updated": n, "same": n, "failed": n}: posts the sync to Telegram
  GET  /health            "ok" (no token)

Every /api call needs the header X-Token: <PC_REMOTE_TOKEN>, and only private/loopback addresses
are served at all. Clients can only pick a job id from JOBS: nothing they send becomes a command.
One run at a time. Each finished run is posted to the bot's Telegram chat.

How the jobs reach the PC:
  power (restart, shut down, boot the other OS) -> the existing /pc key (pc/pc-power[.ps1]), which
      can only run those few commands
  status, sleep, lock, updates, Apollo           -> Ansible playbooks in pc/ansible/ with the
      Ansible key (~/.ssh/pc_ansible_ed25519), set up by pc/install-ansible-windows.ps1 /
      pc/install-ansible-linux.sh
  wake                                           -> a Wake-on-LAN packet from the Pi (MAC from ~/.ssh/pc_wol)

Set up on the Pi: sudo bash scripts/install-pc-remote.sh  (pc/README.md -> "Handheld remote").

CLI (what the installers use to test):  pc_remote.py ping windows|linux   pc_remote.py run <job>

Settings (env; the installer writes PC_REMOTE_TOKEN to /etc/gsbot-pcremote.env):
  PC_REMOTE_TOKEN      required for the server
  PC_REMOTE_HOST/PORT  default 0.0.0.0 / 8790
  PC_NAME              default GamingPC
  PC_HOSTS_FILE        default ~/.ssh/pc_hosts     (same file as the bot's /pc)
  PC_SSH_KEY           default ~/.ssh/pc_power_ed25519
  PC_WOL_FILE          default ~/.ssh/pc_wol       (one line: <mac> [broadcast])
  PC_REMOTE_VENV       default ~/.local/share/pc-remote  (venv/ and collections/ from the installer)
  PC_REMOTE_NOTIFY     1 (default) posts each finished run to Telegram, 0 turns it off
  PC_REMOTE_SAVES_DIR  where handheld saves go (the installer sets it); unset = save backups off
  PC_REMOTE_SAVES_MAX_MB / PC_REMOTE_SAVES_MIN_FREE_MB   largest save (64), free space to keep (1024)
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import handheld_saves  # noqa: E402

REPO = Path(os.environ.get("PI_REPO_DIR", Path(__file__).resolve().parents[1])).resolve()
HOME = Path.home()
SSH_DIR = HOME / ".ssh"


def _path(env: str, default: Path) -> Path:
    return Path(os.path.expanduser(os.environ.get(env) or str(default)))


HOSTS_FILE = _path("PC_HOSTS_FILE", SSH_DIR / "pc_hosts")
POWER_KEY = _path("PC_SSH_KEY", SSH_DIR / "pc_power_ed25519")
KNOWN = SSH_DIR / "pc_known_hosts"
WOL_FILE = _path("PC_WOL_FILE", SSH_DIR / "pc_wol")
VENV = _path("PC_REMOTE_VENV", HOME / ".local" / "share" / "pc-remote")
ANSIBLE_DIR = REPO / "pc" / "ansible"
PC_NAME = os.environ.get("PC_NAME") or "GamingPC"
OSES = ("windows", "linux")
MAX_BODY = 4096

# id -> (label, confirm needed, seconds allowed). The order is the order clients show.
JOBS: "OrderedDict[str, tuple[str, bool, int]]" = OrderedDict([
    ("status", ("Status", False, 120)),
    ("wake", ("Wake", False, 360)),
    ("gamenight", ("Game night", False, 900)),
    ("lock", ("Lock screen", False, 120)),
    ("wsl-status", ("WSL status", False, 180)),
    ("wsl-restart", ("Restart WSL", True, 300)),
    ("wsl-stop", ("Stop WSL", True, 180)),
    ("sleep", ("Sleep", True, 120)),
    ("updates", ("Install updates", True, 7200)),
    ("other-os", ("Boot the other OS", True, 900)),
    ("restart", ("Restart", True, 600)),
    ("shutdown", ("Shut down", True, 120)),
])


class JobError(Exception):
    """A run ended with a message for the person (no traceback)."""


# ── the PC: addresses, which OS is up ──────────────────────────────────────────────────

def read_hosts(path: Path | None = None) -> dict[str, tuple[str, int, str]]:
    """{os: (host, port, user)} from the /pc installers' file (<linux|windows> <host> <port> <user>)."""
    out: dict[str, tuple[str, int, str]] = {}
    try:
        lines = (path or HOSTS_FILE).read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        parts = line.split()
        if len(parts) == 4 and parts[0] in OSES and parts[2].isdigit():
            out[parts[0]] = (parts[1], int(parts[2]), parts[3])
    return out


def port_open(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def current_os(hosts: dict[str, tuple[str, int, str]] | None = None) -> str:
    """'windows', 'linux' or 'off'. Windows listens on its own port (2222), so one check each."""
    hosts = read_hosts() if hosts is None else hosts
    for name in OSES:
        if name in hosts and port_open(hosts[name][0], hosts[name][1]):
            return name
    return "off"


# ── Wake-on-LAN ────────────────────────────────────────────────────────────────────────

MAC_RE = re.compile(r"^([0-9A-Fa-f]{2})([:-]?)([0-9A-Fa-f]{2})(\2[0-9A-Fa-f]{2}){4}$")


def parse_mac(text: str) -> bytes:
    text = text.strip()
    if not MAC_RE.match(text):
        raise ValueError(f"not a MAC address: {text[:20]!r}")
    return bytes.fromhex(re.sub(r"[:-]", "", text))


def magic_packet(mac: str) -> bytes:
    return b"\xff" * 6 + parse_mac(mac) * 16


def read_wol(path: Path | None = None) -> tuple[str, str] | None:
    """(mac, broadcast) from ~/.ssh/pc_wol, written by the PC installers."""
    try:
        parts = (path or WOL_FILE).read_text().split()
    except OSError:
        return None
    if not parts:
        return None
    parse_mac(parts[0])
    bcast = parts[1] if len(parts) > 1 else "255.255.255.255"
    ipaddress.IPv4Address(bcast)
    return parts[0], bcast


def send_wol(mac: str, broadcast: str) -> None:
    pkt = magic_packet(mac)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for port in (9, 7):
            s.sendto(pkt, (broadcast, port))


# ── the two ways in: /pc's power key, and Ansible ──────────────────────────────────────

def power(os_name: str, command: str, hosts: dict | None = None) -> str:
    """Run one pc-power command (status/reboot/shutdown/reboot-linux/reboot-windows) with /pc's key."""
    hosts = read_hosts() if hosts is None else hosts
    if os_name not in hosts:
        raise JobError(f"{os_name} isn't set up for /pc yet (pc/README.md)")
    host, port, user = hosts[os_name]
    cmd = ["ssh", "-i", str(POWER_KEY), "-p", str(port), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
           "-o", f"UserKnownHostsFile={KNOWN}", "-o", "StrictHostKeyChecking=yes",
           "-o", "ConnectTimeout=5", f"{user}@{host}", command]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise JobError(f"pc-power {command} didn't answer in 60 s") from None
    line = (r.stdout.strip().splitlines() or [r.stderr.strip()[-200:] or "no answer"])[-1]
    if not line.startswith("OK"):
        raise JobError(line)
    return line[2:].strip()


def ansible_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update({
        "ANSIBLE_CONFIG": str(ANSIBLE_DIR / "ansible.cfg"),
        "ANSIBLE_COLLECTIONS_PATH": str(VENV / "collections"),
        "ANSIBLE_NOCOLOR": "1",
        "ANSIBLE_FORCE_COLOR": "0",
        "PC_HOSTS_FILE": str(HOSTS_FILE),
    })
    return env


def playbook(name: str, os_name: str, timeout: int, log: list[str] | None = None,
             extra: dict | None = None) -> str:
    """Run pc/ansible/<name>.yml on the PC's running OS. Returns the one-line result it writes."""
    exe = VENV / "venv" / "bin" / "ansible-playbook"
    if not exe.exists():
        raise JobError("Ansible isn't installed on the Pi yet: sudo bash scripts/install-pc-remote.sh")
    with tempfile.TemporaryDirectory(prefix="pc-remote-") as tmp:
        result = Path(tmp) / "result.txt"
        ev = {"pc_remote_result": str(result)}
        if extra:
            ev.update(extra)
        cmd = [str(exe), str(ANSIBLE_DIR / f"{name}.yml"), "--limit", f"{os_name}",
               "-e", json.dumps(ev)]
        try:
            proc = subprocess.Popen(cmd, cwd=ANSIBLE_DIR, env=ansible_env(), stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True)
        except OSError as e:
            raise JobError(f"couldn't start ansible-playbook: {e}") from None
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        tail: list[str] = []
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.rstrip()
                if line:
                    tail.append(line)
                    del tail[:-40]
                    if log is not None:
                        log.append(line)
                        del log[:-40]
            code = proc.wait()
        finally:
            timer.cancel()
        if code != 0:
            hint = next((l for l in reversed(tail) if "fatal:" in l or "UNREACHABLE" in l or "msg" in l),
                        tail[-1] if tail else "")
            raise JobError(f"{name} failed (exit {code}): {hint[-300:]}")
        try:
            return result.read_text().strip() or "done"
        except OSError:
            return "done"


# ── the jobs ───────────────────────────────────────────────────────────────────────────

def wait_for(wanted: tuple[str, ...], seconds: int, step: float = 5.0) -> str:
    until = time.monotonic() + seconds
    while True:
        now = current_os()
        if now in wanted or time.monotonic() >= until:
            return now
        time.sleep(step)


def need_on() -> str:
    now = current_os()
    if now == "off":
        raise JobError(f"{PC_NAME} is off (or not answering). Try Wake first.")
    return now


def job_wake(log: list[str]) -> str:
    now = current_os()
    if now != "off":
        return f"{PC_NAME} is already on ({now})"
    wol = read_wol()
    if not wol:
        raise JobError("no MAC address for Wake-on-LAN yet: run the PC's Ansible installer (pc/README.md)")
    send_wol(*wol)
    log.append(f"magic packet sent to {wol[0]} via {wol[1]}")
    now = wait_for(OSES, 300)
    if now == "off":
        raise JobError("sent the wake packet, but the PC didn't answer within 5 minutes "
                       "(Wake-on-LAN off in the BIOS or the network card?)")
    return f"{PC_NAME} is up ({now})"


def job_gamenight(log: list[str]) -> str:
    if current_os() == "off":
        log.append(job_wake(log))
    if current_os() == "linux":
        log.append("in Omarchy: rebooting into Windows")
        power("linux", "reboot-windows")
        time.sleep(20)
        if wait_for(("windows",), 300) != "windows":
            raise JobError("asked Omarchy to boot Windows, but Windows didn't answer within 5 minutes")
    return playbook("apollo", "windows", 180, log) + ". Open Moonlight on the handheld."


def run_job(job: str, log: list[str]) -> str:
    if job == "wake":
        return job_wake(log)
    if job == "gamenight":
        return job_gamenight(log)
    now = need_on()
    if job == "restart":
        return power(now, "reboot")
    if job == "shutdown":
        return power(now, "shutdown")
    if job == "other-os":
        return power(now, "reboot-linux" if now == "windows" else "reboot-windows")
    if job in ("status", "sleep", "lock", "updates"):
        return playbook(job, now, JOBS[job][2], log)
    if job.startswith("wsl-"):
        if now != "windows":
            raise JobError(f"WSL only runs on Windows; {PC_NAME} is in {now} now. "
                           "Boot the other OS first.")
        return playbook("wsl", "windows", JOBS[job][2], log,
                        extra={"pc_remote_wsl": job[len("wsl-"):]})
    raise JobError(f"unknown job {job}")


# ── runs: one at a time, kept in memory ────────────────────────────────────────────────

class Runs:
    def __init__(self, runner=run_job, notify=None) -> None:
        self.runner = runner
        self.notify = notify or telegram
        self.lock = threading.Lock()
        self.runs: "OrderedDict[str, dict]" = OrderedDict()
        self.busy: str | None = None

    def start(self, job: str) -> str:
        with self.lock:
            if self.busy:
                raise JobError(f"busy: {self.runs[self.busy]['job']} is still running")
            rid = secrets.token_hex(6)
            self.runs[rid] = {"id": rid, "job": job, "state": "running", "message": "", "log": [],
                              "started": time.time()}
            while len(self.runs) > 20:
                self.runs.popitem(last=False)
            self.busy = rid
        threading.Thread(target=self._go, args=(rid,), daemon=True).start()
        return rid

    def _go(self, rid: str) -> None:
        run = self.runs[rid]
        try:
            run["message"] = self.runner(run["job"], run["log"])
            run["state"] = "ok"
        except JobError as e:
            run["message"], run["state"] = str(e), "failed"
        except Exception as e:   # never leave a run "running"
            logging.exception("run %s", rid)
            run["message"], run["state"] = f"error: {e}", "failed"
        finally:
            with self.lock:
                self.busy = None
        try:
            mark = "✅" if run["state"] == "ok" else "❌"
            self.notify(f"🎮 Handheld remote: {JOBS[run['job']][0]} on {PC_NAME} {mark}\n{run['message']}")
        except Exception:
            logging.exception("notify")

    def get(self, rid: str) -> dict | None:
        run = self.runs.get(rid)
        if run is None:
            return None
        return {k: (list(v) if k == "log" else v) for k, v in run.items()}


def telegram(text: str) -> None:
    if os.environ.get("PC_REMOTE_NOTIFY", "1") == "0":
        return
    env = {}
    try:
        for line in (REPO / "scripts" / "gsbot" / ".env").read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("'\"")
    except OSError:
        return
    token, chat = env.get("TELEGRAM_BOT_TOKEN"), env.get("TELEGRAM_ALLOWED_USER_ID")
    if not token or not chat:
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=15).read()


# ── HTTP ───────────────────────────────────────────────────────────────────────────────

def client_allowed(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_loopback


def token_ok(given: str | None, token: str) -> bool:
    return bool(token) and given is not None and hmac.compare_digest(given.encode(), token.encode())


def check_run_request(body: dict) -> str:
    job = body.get("job")
    if not isinstance(job, str) or job not in JOBS:
        raise ValueError("unknown job")
    if JOBS[job][1] and body.get("confirm") is not True:
        raise ValueError(f"{job} needs \"confirm\": true")
    return job


def make_handler(token: str, runs: Runs, state=current_os):
    class Handler(BaseHTTPRequestHandler):
        server_version = "pc-remote"

        def log_message(self, fmt, *args):   # no token or query in the journal
            logging.info("%s %s", self.address_string(), fmt % args if "%" in fmt else fmt)

        def _send(self, code: int, body, ctype: str = "application/json") -> None:
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if "charset" not in ctype else ""))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _gate(self, api: bool) -> bool:
            if not client_allowed(self.client_address[0]):
                self._send(403, {"error": "home network only"})
                return False
            if api and not token_ok(self.headers.get("X-Token"), token):
                self._send(401, {"error": "bad or missing X-Token"})
                return False
            return True

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/health":
                self._send(200, "ok", "text/plain")
                return
            if not self._gate(api=path.startswith("/api/")):
                return
            if path == "/":
                self._send(200, PAGE, "text/html")
            elif path == "/api/state":
                self._send(200, {"pc": PC_NAME, "os": state(), "busy": runs.busy})
            elif path == "/api/jobs":
                self._send(200, [{"id": k, "label": v[0], "confirm": v[1]} for k, v in JOBS.items()])
            elif path.startswith("/api/runs/"):
                run = runs.get(path.rsplit("/", 1)[-1])
                self._send(200, run) if run else self._send(404, {"error": "no such run"})
            else:
                self._send(404, {"error": "not found"})

        def _json_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= MAX_BODY:   # a negative length would make read() wait for the client to hang up
                raise ValueError("bad Content-Length" if length < 0 else "body too big")
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("send a JSON object")
            return body

        def _save_upload(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", ""))
                if length < 0:
                    raise ValueError
            except ValueError:
                self.close_connection = True
                self._send(411, {"error": "Content-Length needed"})
                return
            try:
                device = handheld_saves.check_device(self.headers.get("X-Device"))
                parts = handheld_saves.check_path(self.headers.get("X-Save-Path"))
                stored = handheld_saves.store(handheld_saves.saves_dir(), device, parts, self.rfile, length)
            except handheld_saves.SaveError as e:
                self.close_connection = True   # the body may be unread
                self._send(e.code, {"error": str(e)})
                return
            except OSError as e:
                self.close_connection = True
                logging.warning("save upload: %s", e)
                self._send(500, {"error": "couldn't write the save on the Pi"})
                return
            self._send(200, {"stored": stored})

        def do_POST(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if not self._gate(api=True):
                return
            if path == "/api/saves/upload":
                self._save_upload()
                return
            if path not in ("/api/run", "/api/saves/done"):
                self._send(404, {"error": "not found"})
                return
            try:
                body = self._json_body()
                if path == "/api/saves/done":
                    device = handheld_saves.check_device(self.headers.get("X-Device"))
                    counts = handheld_saves.check_done(body)
                else:
                    job = check_run_request(body)
            except handheld_saves.SaveError as e:
                self._send(e.code, {"error": str(e)})
                return
            except (ValueError, json.JSONDecodeError) as e:
                self._send(400, {"error": str(e)})
                return
            if path == "/api/saves/done":
                try:
                    runs.notify(handheld_saves.summary(device, counts))
                except Exception:
                    logging.exception("notify")
                self._send(200, {"ok": True})
                return
            try:
                self._send(202, {"id": runs.start(job)})
            except JobError as e:
                self._send(409, {"error": str(e)})

    return Handler


PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PC remote</title><style>
body{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:0;padding:16px;max-width:520px}
button{display:block;width:100%;margin:6px 0;padding:14px;font-size:17px;border:0;border-radius:10px;background:#2b2b2b;color:#eee}
button.risky{background:#4a2323}#out{white-space:pre-wrap;color:#aaa;margin-top:12px;font-size:14px}
</style></head><body><h2 id="st">PC remote</h2><div id="jobs"></div><div id="out"></div><script>
let tok=localStorage.getItem('pcremote');
if(!tok){tok=prompt('Token (from scripts/install-pc-remote.sh)');if(tok)localStorage.setItem('pcremote',tok)}
const H={'X-Token':tok||'','Content-Type':'application/json'},out=document.getElementById('out');
async function api(p,o){const r=await fetch(p,Object.assign({headers:H},o||{}));
 if(r.status==401){localStorage.removeItem('pcremote');out.textContent='Wrong token, reload to try again'}return r.json()}
async function state(){const s=await api('/api/state');document.getElementById('st').textContent=s.pc+': '+s.os+(s.busy?' (busy)':'')}
async function run(j){if(j.confirm&&!confirm(j.label+'?'))return;
 const r=await api('/api/run',{method:'POST',body:JSON.stringify({job:j.id,confirm:j.confirm})});
 if(!r.id){out.textContent=r.error;return}out.textContent=j.label+'…';
 const t=setInterval(async()=>{const x=await api('/api/runs/'+r.id);
  out.textContent=j.label+': '+x.state+'\\n'+(x.message||x.log.slice(-3).join('\\n'));
  if(x.state!='running'){clearInterval(t);state()}},2000)}
api('/api/jobs').then(js=>{for(const j of js){const b=document.createElement('button');b.textContent=j.label;
 if(j.confirm)b.className='risky';b.onclick=()=>run(j);document.getElementById('jobs').appendChild(b)}});
state();setInterval(state,15000);
</script></body></html>"""


def serve() -> None:
    token = os.environ.get("PC_REMOTE_TOKEN", "").strip()
    if len(token) < 16:
        sys.exit("PC_REMOTE_TOKEN is missing or too short (scripts/install-pc-remote.sh writes it)")
    host = os.environ.get("PC_REMOTE_HOST") or "0.0.0.0"
    port = int(os.environ.get("PC_REMOTE_PORT") or 8790)
    httpd = ThreadingHTTPServer((host, port), make_handler(token, Runs()))
    logging.info("pc-remote on http://%s:%s", host, port)
    httpd.serve_forever()


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if argv[:1] == ["ping"] and len(argv) == 2 and argv[1] in OSES:
        exe = VENV / "venv" / "bin" / "ansible"
        module = "ansible.windows.win_ping" if argv[1] == "windows" else "ansible.builtin.ping"
        return subprocess.run([str(exe), argv[1], "-o", "-m", module], cwd=ANSIBLE_DIR, env=ansible_env()).returncode
    if argv[:1] == ["run"] and len(argv) == 2 and argv[1] in JOBS:
        log: list[str] = []
        try:
            print("OK", run_job(argv[1], log))
            return 0
        except JobError as e:
            print("ERR", e)
            return 1
    if argv:
        print(f"usage: {Path(__file__).name} [ping windows|linux | run {'|'.join(JOBS)}]")
        return 2
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
