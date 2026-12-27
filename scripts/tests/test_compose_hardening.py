"""Hardening rules for docker-compose.yml, checked on every PR (Pi check `scripts`).

Every service either follows a rule or is listed below with the reason it can't. So a new
service has to make a choice: add the health check and no-new-privileges, or say why not.

  - a health check, so Docker, scripts/deploy_health.py and scripts/safe-update.sh know when an
    app stopped answering (not just when its process died);
  - security_opt no-new-privileges, so no process inside can gain root through a setuid file;
  - cap_drop: the Linux capabilities in x-cap-drop (raw sockets, device nodes, chroot, ...)
    are dropped, unless the service is listed below with the one it keeps and why;
  - the apps that only read the media library (Plex, Jellyfin) mount it read-only;
  - only socket-proxy-ro holds the Docker socket (whoever has it can do anything on the machine), it has
    no network, and only docker-stats shares the volume with its own socket.

Only the standard library: the file is read line by line, which its layout allows
(services at 2 spaces, their keys at 4). A sanity test makes sure every service was found.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.yml"

# service -> why it has no health check of its own in docker-compose.yml
NO_COMPOSE_HEALTHCHECK = {
    "gluetun": "the image has one (/gluetun-entrypoint healthcheck)",
    "pihole": "the image has one (a DNS lookup of pi.hole)",
    "kometa": "no server to ask: it runs on a schedule",
    "watchsync": "no server to ask: it syncs on a timer",
}

# service -> why it can't run with no-new-privileges
NO_NEW_PRIVILEGES_EXCEPTIONS = {
    "pihole": "pihole-FTL gets its network capabilities from file capabilities, which it blocks",
    "flaresolverr": "Chromium may start its setuid sandbox helper, which it blocks",
}

# The capabilities x-cap-drop removes. A service drops them all (or ALL), or is listed here.
CAP_DROP = {"AUDIT_WRITE", "MKNOD", "NET_BIND_SERVICE", "NET_RAW", "SETFCAP", "SYS_CHROOT"}
# service -> (capabilities from CAP_DROP it keeps, why)
CAP_KEEP = {
    "gluetun": (set(CAP_DROP), "its firewall and DNS need raw sockets and port 53; it adds NET_ADMIN"),
    "pihole": (set(CAP_DROP), "DNS on 53 and DHCP need low ports and raw sockets"),
    "flaresolverr": ({"SYS_CHROOT"}, "Chromium's sandbox may chroot"),
}
# apps that only read the library: every mount but /config is read-only
MEDIA_READERS = {"plex", "jellyfin"}
# ...except these container folders, each with the reason it must be writable. Never one inside /media.
MEDIA_WRITABLE = {
    "jellyfin": {"/recordings": "Live TV recordings: in /config they would fill the app-data drive"},
}
# whoever holds it can do anything on the machine: only the read-only filter does
DOCKER_SOCKET_HOLDERS = {"socket-proxy-ro"}
PROXY_VOLUME = "docker-ro"          # holds the socket the filter answers on
PROXY_CONFIG = ROOT / "monitoring" / "docker-stats" / "haproxy.cfg"


def services(text: str) -> dict[str, list[str]]:
    """{service name: its lines} from the top-level services: block."""
    out: dict[str, list[str]] = {}
    current = None
    in_services = False
    for line in text.splitlines():
        if re.match(r"^\S", line):
            in_services = line.startswith("services:")
            current = None
            continue
        if not in_services:
            continue
        m = re.match(r"^  ([A-Za-z0-9][A-Za-z0-9_.-]*):\s*(#.*)?$", line)
        if m:
            current = m.group(1)
            out[current] = []
        elif current:
            out[current].append(line)
    return out


def has_key(lines: list[str], key: str) -> bool:
    return any(re.match(rf"^    {key}:", ln) for ln in lines)


def has_no_new_privileges(lines: list[str]) -> bool:
    return any(re.match(r"^\s*- [\"']?no-new-privileges(:true)?[\"']?\s*(#.*)?$", ln) for ln in lines)


def anchors(text: str) -> dict[str, set[str]]:
    """{anchor: its items} for one-line list anchors like `x-a: &a [X, Y]`."""
    return {m.group(1): {x.strip() for x in m.group(2).split(",") if x.strip()}
            for m in re.finditer(r"^\S[^:]*:\s*&(\S+)\s*\[([^\]]*)\]", text, re.M)}


def dropped_caps(lines: list[str], anch: dict[str, set[str]]) -> set[str]:
    """The service's cap_drop, written as [A, B], *anchor or a list of - A lines."""
    for i, ln in enumerate(lines):
        m = re.match(r"^    cap_drop:\s*(.*?)\s*(#.*)?$", ln)
        if not m:
            continue
        v = m.group(1)
        if v.startswith("["):
            return {x.strip() for x in v.strip("[]").split(",") if x.strip()}
        if v.startswith("*"):
            return set(anch.get(v[1:], set()))
        out = set()
        for nxt in lines[i + 1:]:
            mm = re.match(r"^      - (\S+)", nxt)
            if not mm:
                break
            out.add(mm.group(1))
        return out
    return set()


def volumes(lines: list[str]) -> list[str]:
    """The service's volume entries (host:container[:options])."""
    out, inside = [], False
    for ln in lines:
        if re.match(r"^    volumes:", ln):
            inside = True
            continue
        if inside:
            if re.match(r"^    \S", ln):
                break
            m = re.match(r"^      - ([^#\s]+)", ln)
            if m:
                out.append(m.group(1).strip("'\""))
    return out


class ComposeHardeningTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = COMPOSE.read_text()
        cls.svcs = services(cls.text)

    def test_parser_found_every_service(self):
        names = re.findall(r"^    container_name:\s*(\S+)", self.text, re.M)
        self.assertGreater(len(self.svcs), 10)
        self.assertEqual(sorted(names), sorted(self.svcs), "a service has no container_name, or the parser missed one")

    def test_every_server_has_a_health_check(self):
        missing = [s for s, lines in self.svcs.items()
                   if not has_key(lines, "healthcheck") and s not in NO_COMPOSE_HEALTHCHECK]
        self.assertEqual(missing, [], "add a healthcheck:, or list the service in NO_COMPOSE_HEALTHCHECK with the reason")

    def test_every_service_has_no_new_privileges(self):
        missing = [s for s, lines in self.svcs.items()
                   if not has_no_new_privileges(lines) and s not in NO_NEW_PRIVILEGES_EXCEPTIONS]
        self.assertEqual(missing, [], "add security_opt: [no-new-privileges:true], or list it in NO_NEW_PRIVILEGES_EXCEPTIONS")

    def test_health_checks_have_a_start_period(self):
        # without one, a slow first start counts as failures and the deploy rolls back
        for s, lines in self.svcs.items():
            if has_key(lines, "healthcheck"):
                with self.subTest(service=s):
                    self.assertTrue(any(re.match(r"^\s+start_period:", ln) for ln in lines))

    def test_every_service_drops_the_capabilities_it_doesnt_need(self):
        anch = anchors(self.text)
        self.assertEqual(anch.get("cap_drop"), CAP_DROP, "x-cap-drop and CAP_DROP here must list the same")
        for s, lines in self.svcs.items():
            with self.subTest(service=s):
                dropped = dropped_caps(lines, anch)
                if "ALL" in dropped:
                    continue
                keep = CAP_KEEP.get(s, (set(), ""))[0]
                self.assertEqual(sorted(CAP_DROP - keep - dropped), [],
                                 "add cap_drop: *cap_drop, or list what it keeps in CAP_KEEP with the reason")
                self.assertEqual(sorted(keep & dropped), [], "it drops what CAP_KEEP says it keeps: update CAP_KEEP")

    def test_media_readers_mount_the_library_read_only(self):
        for s in MEDIA_READERS:
            vols = volumes(self.svcs[s])
            self.assertTrue(vols, s)
            for v in vols:
                parts = v.split(":")
                if parts[1] == "/config" or parts[1] in MEDIA_WRITABLE.get(s, {}):
                    continue
                with self.subTest(service=s, volume=v):
                    self.assertIn("ro", parts[2].split(",") if len(parts) > 2 else [])

    def test_writable_media_folders_are_few_named_and_outside_the_library(self):
        for s, folders in MEDIA_WRITABLE.items():
            mounted = {v.split(":")[1] for v in volumes(self.svcs[s])}
            for folder, why in folders.items():
                with self.subTest(service=s, folder=folder):
                    self.assertTrue(why)
                    self.assertIn(folder, mounted, "the exception names a mount that is gone: remove it")
                    self.assertFalse(folder == "/media" or folder.startswith("/media/"),
                                     "a writable folder inside the library defeats the read-only library")
        self.assertNotIn("/recordings", {v.split(":")[1] for v in volumes(self.svcs["plex"])})

    def test_writable_media_folders_are_made_only_on_a_mounted_drive(self):
        # Docker makes a missing bind folder as root, and on the SD card when its drive isn't mounted
        for s, folders in MEDIA_WRITABLE.items():
            hosts = {v.split(":")[1]: v.split(":")[0] for v in volumes(self.svcs[s])}
            for folder in folders:
                host = hosts[folder]
                for f in ("install.sh", "scripts/pi-deploy.sh", "scripts/pi-recovery-setup.sh"):
                    text = (ROOT / f).read_text()
                    with self.subTest(folder=host, script=f):
                        self.assertIn(f"mkdir -p {host}", text)
                        at = text.index(f"mkdir -p {host}")
                        guard = text[max(0, at - 400):at]
                        self.assertIn('!= "$(stat -c %d /)"', guard, "make it only when its drive is mounted")

    def test_mounts_inside_a_read_only_bind_have_their_folder_made(self):
        # Docker can't make a mountpoint inside a read-only bind, so the container won't start
        # unless the folder already exists on the host: install.sh, pi-deploy.sh and a rebuild make it.
        makers = {f: (ROOT / f).read_text()
                  for f in ("install.sh", "scripts/pi-deploy.sh", "scripts/pi-recovery-setup.sh")}
        for s, lines in self.svcs.items():
            vols = [v.split(":") for v in volumes(lines)]
            ro = [(h, c) for h, c, *o in vols if o and "ro" in o[0].split(",") and h.startswith("/")]
            for h, c, *_ in vols:
                for rh, rc in ro:
                    if c != rc and c.startswith(rc.rstrip("/") + "/"):
                        need = rh.rstrip("/") + c[len(rc.rstrip("/")):]
                        for f, text in makers.items():
                            with self.subTest(service=s, mount=c, script=f):
                                self.assertIn(f"mkdir -p {need}", text)

    def test_only_socket_proxy_holds_the_docker_socket(self):
        holders = {s for s, lines in self.svcs.items()
                   if any(v.split(":")[0] in ("/var/run/docker.sock", "/run/docker.sock") for v in volumes(lines))}
        self.assertEqual(holders, DOCKER_SOCKET_HOLDERS)
        self.assertIn("/var/run/docker.sock:/var/run/docker.sock:ro", volumes(self.svcs["socket-proxy-ro"]))

    def test_only_docker_stats_can_reach_the_docker_proxy(self):
        # over a network, every program on the Pi could read all containers' settings, secrets included
        proxy = self.svcs["socket-proxy-ro"]
        self.assertTrue(any(re.match(r"^    network_mode: [\"']?none[\"']?\s*(#.*)?$", ln) for ln in proxy))
        for key in ("networks", "ports", "expose"):
            self.assertFalse(has_key(proxy, key), key)
        named = {v.split(":")[0] for v in volumes(proxy) if not v.startswith((".", "/"))}
        self.assertEqual(named, {PROXY_VOLUME})
        users = {s: v for s, lines in self.svcs.items() for v in volumes(lines) if v.split(":")[0] == PROXY_VOLUME}
        self.assertEqual(sorted(users), ["docker-stats", "socket-proxy-ro"])
        self.assertTrue(users["docker-stats"].endswith(":ro"))
        # sharing its namespaces, volumes, or Docker's own folder would be another way in
        for s, lines in self.svcs.items():
            with self.subTest(service=s):
                self.assertNotRegex("\n".join(lines), r"(service|container):socket-proxy-ro")
                self.assertFalse(has_key(lines, "volumes_from"))
        self.assertIn("./monitoring/docker-stats/haproxy.cfg:/templates/haproxy.cfg:ro", volumes(proxy))

    def test_docker_proxy_listens_on_its_socket_and_its_own_loopback_only(self):
        binds = re.findall(r"^\s*bind (.+)$", PROXY_CONFIG.read_text(), re.M)
        self.assertEqual(binds, ["unix@/docker-ro/docker.sock uid 65534 gid 65534 mode 600", "127.0.0.1:2375"])

    def test_docker_proxy_lets_through_only_what_docker_stats_asks(self):
        config = PROXY_CONFIG.read_text()
        self.assertEqual(re.findall(r"^\s*http-request (.+)$", config, re.M), [
            "deny if !{ method GET }", "deny if { req.hdr(Upgrade) -m found }", "deny if !exporter_path",
            "deny if !{ method GET } || !{ url /_ping }"])
        allowed = re.compile(re.search(r"acl exporter_path url -m reg '(.+)'", config)[1])
        cid = "a1" * 32
        for url in ("/_ping", "/containers/json", "/containers/json?all=1", "/v1.52/containers/json",
                    f"/containers/{cid}/json", f"/containers/{cid}/stats?stream=false&one-shot=true"):
            with self.subTest(url=url):
                self.assertTrue(allowed.search(url))
        for url in ("/info", "/images/json", "/events", "/version", f"/containers/{cid}/logs", f"/containers/{cid}/top",
                    f"/containers/{cid}/archive?path=/", f"/containers/{cid}/export", f"/containers/{cid}/attach/ws",
                    f"/containers/{cid}/exec", f"/containers/{cid}/logs?x=/json", f"/containers/{cid}/logs/../json",
                    f"/containers/{cid}/%6cogs", f"/containers/{cid}%2flogs?/json", "//containers/json",
                    "/containers//json", "/containers/../images/json", "/v1.52/../containers/json", "/containers/json/",
                    "http://docker/containers/json", "/libpod/containers/json"):
            with self.subTest(url=url):
                self.assertFalse(allowed.search(url))

    def test_flaresolverr_answers_this_machine_only(self):
        # it has no login: whoever reaches it can make a browser open pages through the VPN
        ports = [ln.split("#")[0].strip() for ln in self.svcs["gluetun"] if "8191" in ln and "- " in ln]
        self.assertEqual(ports, ["- 127.0.0.1:8191:8191"])

    def test_every_service_has_a_memory_limit(self):
        # one runaway container must not freeze a 4 GB Pi
        self.assertEqual([s for s, lines in self.svcs.items() if not has_key(lines, "mem_limit")], [])

    def test_exception_lists_name_real_services(self):
        stale = [s for s in [*NO_COMPOSE_HEALTHCHECK, *NO_NEW_PRIVILEGES_EXCEPTIONS, *CAP_KEEP, *MEDIA_READERS]
                 if s not in self.svcs]
        self.assertEqual(stale, [], "an exception names a service that no longer exists")

    def test_exceptions_are_still_needed(self):
        self.assertEqual([s for s in NO_COMPOSE_HEALTHCHECK if has_key(self.svcs.get(s, []), "healthcheck")], [])
        self.assertEqual([s for s in NO_NEW_PRIVILEGES_EXCEPTIONS if has_no_new_privileges(self.svcs.get(s, []))], [])
        anch = anchors(self.text)
        self.assertEqual([s for s in CAP_KEEP if CAP_DROP <= dropped_caps(self.svcs.get(s, []), anch)], [])

    def test_no_privileged_containers(self):
        self.assertEqual([s for s, lines in self.svcs.items() if any(re.match(r"^    privileged:\s*true", ln) for ln in lines)], [])

    def test_parser_on_a_small_file(self):
        text = ("x-a: &a\n  b: 1\nservices:\n  one:\n    container_name: one\n    healthcheck:\n"
                "      test: [CMD, 'true']\n    security_opt:\n      - no-new-privileges:true\n"
                "  two:  # comment\n    container_name: two\nvolumes:\n  data:\n")
        s = services(text)
        self.assertEqual(sorted(s), ["one", "two"])
        self.assertTrue(has_key(s["one"], "healthcheck") and has_no_new_privileges(s["one"]))
        self.assertFalse(has_key(s["two"], "healthcheck") or has_no_new_privileges(s["two"]))

    def test_cap_and_volume_parsers(self):
        anch = {"a": {"X", "Y"}}
        self.assertEqual(dropped_caps(["    cap_drop: *a   # c"], anch), {"X", "Y"})
        self.assertEqual(dropped_caps(["    cap_drop: [X, Z]"], anch), {"X", "Z"})
        self.assertEqual(dropped_caps(["    cap_drop:", "      - Q", "      - R", "    labels:"], anch), {"Q", "R"})
        self.assertEqual(dropped_caps(["    image: x"], anch), set())
        self.assertEqual(anchors("x-c: &c [A, B]  # note\nservices:\n"), {"c": {"A", "B"}})
        lines = ["    volumes:", "      # a comment", "      - /a:/config", "      - /b:/media:ro,rslave  # x",
                 "    labels:", "      - /not:/a-volume"]
        self.assertEqual(volumes(lines), ["/a:/config", "/b:/media:ro,rslave"])


if __name__ == "__main__":
    unittest.main()
