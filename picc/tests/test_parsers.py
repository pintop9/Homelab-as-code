"""Parsers against sample output in the shape Debian 12's tools print. No Textual needed."""
import os
import time
import unittest
from unittest import mock

from picc import parsers as P
from picc.model import BAD, IDLE, OK, WARN, Container

PS = """\
{"Command":"\\"/s6-init\\"","ID":"a1b2c3d4e5f6","Image":"pihole/pihole:latest","Labels":"pi.group=network,pi.network=bridge,com.centurylinklabs.watchtower.enable=true","Names":"pihole","Ports":"0.0.0.0:53->53/tcp, 0.0.0.0:53->53/udp, :::53->53/tcp, 0.0.0.0:8053->8053/tcp","State":"running","Status":"Up 3 days (healthy)"}
{"ID":"0f0f0f0f0f0f","Image":"kometateam/kometa","Labels":"pi.group=media","Names":"kometa","Ports":"","State":"exited","Status":"Exited (0) 5 hours ago"}
{"ID":"111111111111","Image":"flaresolverr/flaresolverr","Labels":"","Names":"flaresolverr","Ports":"","State":"restarting","Status":"Restarting (1) 4 seconds ago"}
{"ID":"222222222222","Image":"linuxserver/sonarr","Labels":"pi.group=misc","Names":"sonarr","Ports":"0.0.0.0:6881-6882->6881-6882/udp","State":"exited","Status":"Exited (137) 2 hours ago"}
"""

STATS = """\
{"BlockIO":"0B / 0B","CPUPerc":"1.20%","Container":"a1b2c3d4e5f6","ID":"a1b2c3d4e5f6","MemPerc":"20%","MemUsage":"61MiB / 256MiB","Name":"pihole","NetIO":"1kB / 2kB","PIDs":"12"}
"""

UNITS = """\
docker.service                  loaded    active   running Docker Application Container Engine
gsbot.service                   loaded    active   running GS Telegram bot
offsite-sync.service            loaded    failed   failed  Offsite box sync
pi-auto-update.service          loaded    inactive dead    Pi auto-update
● ghost.service                 not-found inactive dead    ghost.service
"""

SHOW = """\
Id=gsbot.service
FragmentPath=/etc/systemd/system/gsbot.service

Id=docker.service
FragmentPath=/lib/systemd/system/docker.service
"""

TIMERS = """\
NEXT                        LEFT          LAST                        PASSED       UNIT                   ACTIVATES
Wed 2026-12-02 23:10:00 IST 3min 2s left  Wed 2026-12-02 22:05:00 IST 1min 58s ago pi-auto-update.timer   pi-auto-update.service
Thu 2026-12-03 00:00:00 IST 53min left    Wed 2026-12-02 00:00:00 IST 23h ago      logrotate.timer        logrotate.service
-                           -             -                           -            offsite-sync.timer     offsite-sync.service

3 timers listed.
"""

TIMER_SHOW = """\
Id=pi-auto-update.timer
FragmentPath=/etc/systemd/system/pi-auto-update.timer
TimersMonotonic={ OnBootUSec=3min ; next_elapse=3min }
TimersMonotonic={ OnUnitActiveUSec=5min ; next_elapse=1d 2h }
TimersCalendar=

Id=logrotate.timer
FragmentPath=/lib/systemd/system/logrotate.timer
TimersMonotonic=
TimersCalendar={ OnCalendar=*-*-* 00:00:00 ; next_elapse=Thu 2026-12-03 00:00:00 IST }
"""

SS = """\
udp   UNCONN 0      0            0.0.0.0:53         0.0.0.0:*
tcp   LISTEN 0      4096         0.0.0.0:53         0.0.0.0:*
tcp   LISTEN 0      128          0.0.0.0:22         0.0.0.0:*    users:(("sshd",pid=611,fd=3))
tcp   LISTEN 0      128             [::]:22            [::]:*    users:(("sshd",pid=611,fd=4))
tcp   LISTEN 0      4096       127.0.0.1:32401      0.0.0.0:*    users:(("Plex Media Serv",pid=1880,fd=40))
udp   UNCONN 0      0      127.0.0.53%lo:53         0.0.0.0:*
tcp   LISTEN 0      4096               *:8096             *:*    users:(("jellyfin",pid=2210,fd=300))
"""


# The owner's Pi (2026-12): Samba on the home network and both Docker bridges, avahi, cloudflared.
SS_SAMBA = """\
udp   UNCONN 0      0             0.0.0.0:42219      0.0.0.0:*    users:(("avahi-daemon",pid=690,fd=14))
udp   UNCONN 0      0      172.18.255.255:137        0.0.0.0:*    users:(("nmbd",pid=1007,fd=24))
udp   UNCONN 0      0          172.18.0.1:137        0.0.0.0:*    users:(("nmbd",pid=1007,fd=23))
udp   UNCONN 0      0          172.17.0.1:137        0.0.0.0:*    users:(("nmbd",pid=1007,fd=19))
udp   UNCONN 0      0        192.168.1.3:137        0.0.0.0:*    users:(("nmbd",pid=1007,fd=14))
udp   UNCONN 0      0             0.0.0.0:137        0.0.0.0:*    users:(("nmbd",pid=1007,fd=12))
udp   UNCONN 0      0                   *:38034            *:*    users:(("cloudflared",pid=1688,fd=8))
tcp   LISTEN 0      50            0.0.0.0:139        0.0.0.0:*    users:(("smbd",pid=1022,fd=31))
tcp   LISTEN 0      4096                *:20241            *:*    users:(("cloudflared",pid=1688,fd=10))
tcp   LISTEN 0      50               [::]:139           [::]:*    users:(("smbd",pid=1022,fd=29))
"""

# The same ports as an ordinary user sees them: no process names.
SS_SAMBA_NO_ROOT = """\
udp   UNCONN 0      0             0.0.0.0:42219      0.0.0.0:*
udp   UNCONN 0      0          172.17.0.1:137        0.0.0.0:*
udp   UNCONN 0      0             0.0.0.0:137        0.0.0.0:*
udp   UNCONN 0      0          172.17.0.1:138        0.0.0.0:*
udp   UNCONN 0      0                   *:38034            *:*
udp   UNCONN 0      0             0.0.0.0:51000      0.0.0.0:*
tcp   LISTEN 0      50            0.0.0.0:139        0.0.0.0:*
tcp   LISTEN 0      4096                *:20241            *:*
"""

# P.SOCKETS_SCRIPT output: `ps -eo uid=,pid=,comm=`, then /proc/net/{tcp,tcp6,udp,udp6}.
SOCKETS = """\
    0       1 systemd
  107     690 avahi-daemon
  107     695 avahi-daemon
    0    1007 nmbd
    0    1022 smbd
    0    1041 smbd
65532    1688 cloudflared
    0    1700 dockerd
 1000    2100 Plex Media Serv
##NET tcp
  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 00000000:008B 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 2001 1 0 100 0 0 10 0
   1: 0301A8C0:A1B2 0A1B2C3D:01BB 01 00000000:00000000 00:00000000 00000000 65532        0 2002 1 0 20 4 30 10 -1
##NET tcp6
  sl  local_address                         remote_address                        st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 00000000000000000000000000000000:008B 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 2003 1 0 100 0 0 10 0
   1: 00000000000000000000000000000000:4F11 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000 65532        0 2004 1 0 100 0 0 10 0
##NET udp
   sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode ref pointer drops
  100: 00000000:0089 00000000:0000 07 00000000:00000000 00:00000000 00000000     0        0 3001 2 0000000000000000 0
  101: 010011AC:0089 00000000:0000 07 00000000:00000000 00:00000000 00000000     0        0 3002 2 0000000000000000 0
  102: 010011AC:008A 00000000:0000 07 00000000:00000000 00:00000000 00000000     0        0 3003 2 0000000000000000 0
  103: 00000000:A4EB 00000000:0000 07 00000000:00000000 00:00000000 00000000   107        0 3004 2 0000000000000000 0
  104: 00000000:C738 00000000:0000 07 00000000:00000000 00:00000000 00000000     0        0 3005 2 0000000000000000 0
##NET udp6
   sl  local_address                         remote_address                        st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode ref pointer drops
  200: 00000000000000000000000000000000:9492 00000000000000000000000000000000:0000 07 00000000:00000000 00:00000000 00000000 65532        0 4001 2 0000000000000000 0
"""


class Health(unittest.TestCase):
    def test_parse_health(self):
        text = P.SEP.join([
            "0.52 0.40 0.31 1/300 1234",
            "MemTotal:        8000000 kB\nMemFree:  100 kB\nMemAvailable:    2000000 kB",
            "cpu  100 0 100 800 0 0 0 0 0 0",
            "123456.78 400000.00",
            "51234\n49000",
            "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
            "/dev/root 60000000 18000000 40000000 31% /\n"
            "/dev/sda1 1800000000 1650000000 150000000 92% /mnt/HDD\n"
            "/dev/sda1 1800000000 1650000000 150000000 92% /mnt/HDD/bind\n"
            "pool:a 7000000000 5000000000 2000000000 71% /storage",
            "4", "raspberrypi",
        ])
        h, cur = P.parse_health(text, None)
        self.assertEqual(h.hostname, "raspberrypi")
        self.assertEqual(h.cores, 4)
        self.assertEqual(h.load, (0.52, 0.40, 0.31))
        self.assertAlmostEqual(h.mem_percent, 75.0)
        self.assertAlmostEqual(h.temp_c, 51.234)
        self.assertIsNone(h.cpu_percent)          # needs two samples
        self.assertEqual([d.mount for d in h.disks], ["/", "/mnt/HDD", "/storage"])   # bind mount deduped
        self.assertEqual(cur, (200, 1000))
        h2, _ = P.parse_health(text.replace("cpu  100 0 100 800", "cpu  150 0 150 900"), cur)
        self.assertAlmostEqual(h2.cpu_percent, 50.0)

    def test_empty_health_does_not_crash(self):
        h, _ = P.parse_health("", None)
        self.assertEqual(h.disks, [])
        self.assertIsNone(h.temp_c)


class WslDisks(unittest.TestCase):
    def test_wsl_plumbing_is_not_a_disk(self):
        df = """Filesystem 1024-blocks Used Available Capacity Mounted on
/dev/sdb 99148 99148 0 100% /usr/src/linux-headers-6.18.58.1-microsoft-standard-WSL2
drivers 3644771140 1791533352 1853237788 50% /usr/lib/wsl/drivers
/dev/sdd 1055762868 24913636 977145760 3% /
rootfs 7151548 3412 7148136 1% /init
none 7156668 17812 7138856 1% /mnt/wslg
C:\\ 3644771140 1791533352 1853237788 50% /mnt/c
"""
        self.assertEqual([d.mount for d in P.parse_df(df)], ["/", "/mnt/c"])


class Docker(unittest.TestCase):
    def test_ps_and_stats(self):
        cs = P.parse_docker_ps(PS)
        self.assertEqual([c.name for c in cs], ["pihole", "kometa", "flaresolverr", "sonarr"])
        pihole, kometa, flare, sonarr = cs
        self.assertEqual(pihole.group, "network")
        self.assertEqual(pihole.health, "healthy")
        self.assertEqual(pihole.level, OK)
        self.assertEqual(kometa.level, IDLE)       # exited 0: finished cleanly
        self.assertEqual(flare.level, WARN)
        self.assertEqual(sonarr.level, BAD)        # exited 137
        P.apply_docker_stats(cs, STATS)
        self.assertEqual(pihole.cpu, "1.20%")
        self.assertEqual(pihole.mem, "61MiB / 256MiB")

    def test_unhealthy(self):
        c = Container("j", "img", "running", "Up 2 days (unhealthy)")
        self.assertEqual(c.level, BAD)

    def test_published_ports(self):
        ports = P.published_ports(P.parse_docker_ps(PS))
        self.assertEqual(ports[("udp", 53)], "pihole")
        self.assertEqual(ports[("tcp", 8053)], "pihole")
        self.assertEqual(ports[("udp", 6882)], "sonarr")      # ranges expand


class Systemd(unittest.TestCase):
    def test_list_units(self):
        svcs = P.parse_list_units(UNITS)
        self.assertEqual([s.unit for s in svcs],
                         ["docker.service", "gsbot.service", "offsite-sync.service",
                          "pi-auto-update.service", "ghost.service"])
        self.assertEqual(svcs[1].description, "GS Telegram bot")
        self.assertEqual(svcs[2].level, BAD)
        self.assertEqual(svcs[4].load, "not-found")

    def test_custom_units(self):
        paths = {b["Id"]: b["FragmentPath"] for b in P.parse_show_blocks(SHOW)}
        self.assertTrue(P.is_custom_unit(paths["gsbot.service"]))
        self.assertFalse(P.is_custom_unit(paths["docker.service"]))

    def test_timers(self):
        jobs = {j.name: j for j in P.timer_jobs(TIMERS, TIMER_SHOW)}
        self.assertEqual(set(jobs), {"pi-auto-update", "logrotate", "offsite-sync"})
        pa = jobs["pi-auto-update"]
        self.assertEqual(pa.next_run, "in 3min 2s")
        self.assertEqual(pa.last_run, "1min 58s ago")
        self.assertEqual(pa.command, "pi-auto-update.service")
        self.assertEqual(pa.schedule, "3min after boot, every 5min")
        self.assertTrue(pa.custom)
        lr = jobs["logrotate"]
        self.assertEqual(lr.schedule, "every day at 00:00")
        self.assertFalse(lr.custom)
        self.assertEqual(jobs["offsite-sync"].next_run, "never")

    def test_timers_json(self):
        now = 1_800_000_000.0
        text = ('[{"next":%d,"left":%d,"last":%d,"passed":%d,"unit":"pi-auto-update.timer",'
                '"activates":"pi-auto-update.service"},'
                '{"next":null,"left":null,"last":null,"passed":null,"unit":"offsite-sync.timer",'
                '"activates":"offsite-sync.service"},'
                '{"next":%d,"left":%d,"last":0,"passed":0,"unit":"logrotate.timer","activates":"logrotate.service"}]'
                % ((now + 185) * 1e6, (now + 185) * 1e6, (now - 118) * 1e6, (now - 118) * 1e6,
                   (now + 3 * 86400) * 1e6, (now + 3 * 86400) * 1e6))
        jobs = {j.name: j for j in P.timer_jobs(text, TIMER_SHOW, now=now)}
        self.assertEqual(jobs["pi-auto-update"].next_run, "in 3min")
        self.assertEqual(jobs["pi-auto-update"].last_run, "1min ago")
        self.assertEqual(jobs["pi-auto-update"].command, "pi-auto-update.service")
        self.assertEqual(jobs["pi-auto-update"].schedule, "3min after boot, every 5min")
        self.assertEqual(jobs["offsite-sync"].next_run, "never")
        self.assertEqual(jobs["logrotate"].next_run, "in 3 days")
        self.assertEqual(jobs["logrotate"].last_run, "never")

    def test_timers_text_and_json_agree(self):
        # the fallback table and JSON give the same jobs, commands and schedules
        text_jobs = P.timer_jobs(TIMERS, TIMER_SHOW)
        self.assertEqual({(j.name, j.command) for j in text_jobs},
                         {("pi-auto-update", "pi-auto-update.service"), ("logrotate", "logrotate.service"),
                          ("offsite-sync", "offsite-sync.service")})

    def test_bad_json_is_empty_not_a_crash(self):
        self.assertEqual(P.parse_list_timers("[{broken"), [])

    def test_calendar(self):
        self.assertEqual(P.describe_calendar("Sun *-*-* 03:00:00"), "every Sunday at 03:00")
        self.assertEqual(P.describe_calendar("Mon..Fri *-*-* 07:30:00"), "Monday to Friday at 07:30")
        self.assertEqual(P.describe_calendar("*-*-01 04:00:00"), "*-*-01 04:00:00")   # unknown: as written


class Cron(unittest.TestCase):
    def test_describe(self):
        cases = {
            "0 3 * * 0": "every Sunday at 03:00",
            "*/15 * * * *": "every 15 minutes",
            "30 * * * *": "every hour at :30",
            "0 */6 * * *": "every 6 hours at :00",
            "15 4 * * *": "every day at 04:15",
            "0 9 * * 1-5": "Monday to Friday at 09:00",
            "0 9 * * mon,thu": "every Monday and Thursday at 09:00",
            "0 2 1 * *": "on day 1 of every month at 02:00",
            "@reboot": "at boot",
            "* * * * *": "every minute",
            "5 4 1-7 * 6": "5 4 1-7 * 6",
        }
        for expr, want in cases.items():
            self.assertEqual(P.describe_cron(expr), want, expr)

    def test_bundle(self):
        text = """##SRC user pi
# m h dom mon dow command
MAILTO=""
*/5 * * * * /home/pi/check.sh >/dev/null 2>&1
@reboot sleep 30 && /home/pi/start.sh
##SRC user root
0 3 * * 0 /bin/bash /home/pi/Drive/scripts/pi-weekly-maintenance.sh >> /opt/logs/weekly-maintenance.log 2>&1
##SRC file /etc/crontab
SHELL=/bin/sh
17 *	* * *	root	cd / && run-parts --report /etc/cron.hourly
##SRC file /etc/cron.d/e2scrub_all
30 3 * * 0 root test -e /run/systemd/system || SERVICE_MODE=1 /usr/lib/x86_64-linux-gnu/e2fsprogs/e2scrub_all_cron
##SRC parts daily
apt-compat
man-db
##SRC parts weekly
"""
        jobs = P.parse_cron_bundle(text)
        names = [(j.name, j.user, j.custom) for j in jobs]
        self.assertIn(("check.sh", "pi", True), names)
        self.assertIn(("start.sh", "pi", True), names)
        self.assertIn(("pi-weekly-maintenance.sh", "root", True), names)
        weekly = next(j for j in jobs if j.name == "pi-weekly-maintenance.sh")
        self.assertTrue(weekly.command.startswith("/bin/bash /home/pi/Drive/scripts/"))   # named after the script, not bash
        self.assertEqual(weekly.schedule, "every Sunday at 03:00")
        self.assertEqual(weekly.raw, "0 3 * * 0")
        self.assertEqual(weekly.source, "crontab of root")
        hourly = next(j for j in jobs if j.source == "/etc/crontab")
        self.assertEqual(hourly.name, "cron.hourly")
        self.assertFalse(hourly.custom)                 # run-parts = the OS's own
        self.assertEqual(hourly.user, "root")
        e2 = next(j for j in jobs if j.source == "/etc/cron.d/e2scrub_all")
        self.assertFalse(e2.custom)
        self.assertIn(("man-db", "root", False), names)
        self.assertEqual(len(jobs), 7)


class Listeners(unittest.TestCase):
    def test_ss(self):
        ls = P.parse_ss(SS)
        keys = [l.key for l in ls]
        self.assertIn("udp:0.0.0.0:53", keys)
        self.assertEqual(keys.count("tcp:0.0.0.0:22"), 1)      # IPv4 + IPv6 wildcard merged
        self.assertIn("udp:127.0.0.53%lo:53", keys)
        ssh = next(l for l in ls if l.key == "tcp:0.0.0.0:22")
        self.assertEqual((ssh.process, ssh.pid), ("sshd", 611))
        plex = next(l for l in ls if l.port == 32401)
        self.assertTrue(plex.local_only)
        self.assertEqual(plex.reach, "this machine only")
        jf = next(l for l in ls if l.port == 8096)
        self.assertEqual(jf.address, "0.0.0.0")
        self.assertFalse(jf.local_only)
        self.assertTrue(next(l for l in ls if l.key == "udp:127.0.0.53%lo:53").local_only)
        self.assertEqual([l.port for l in ls], sorted(l.port for l in ls))

    def test_one_row_per_port(self):
        ls = P.parse_ss(SS_SAMBA)
        n137 = [l for l in ls if l.port == 137 and l.proto == "udp"]
        self.assertEqual(len(n137), 1)                          # 5 addresses, one row
        self.assertEqual(n137[0].address, "0.0.0.0")
        self.assertEqual(n137[0].key, "udp:0.0.0.0:137")
        self.assertIn("172.17.0.1", n137[0].addresses)
        self.assertEqual(n137[0].addresses[0], "0.0.0.0")
        self.assertEqual(len([l for l in ls if l.port == 139]), 1)   # IPv4 + IPv6
        # local-only and whole-network listeners on one port stay apart
        two = P.parse_ss("udp UNCONN 0 0 127.0.0.1:53 0.0.0.0:*\nudp UNCONN 0 0 0.0.0.0:53 0.0.0.0:*\n")
        self.assertEqual(len(two), 2)
        # so do two different programs on one port
        diff = P.parse_ss('udp UNCONN 0 0 10.0.0.1:67 0.0.0.0:* users:(("dnsmasq",pid=5,fd=3))\n'
                          'udp UNCONN 0 0 10.0.0.2:67 0.0.0.0:* users:(("dhcpd",pid=6,fd=3))\n')
        self.assertEqual(sorted(l.process for l in diff), ["dhcpd", "dnsmasq"])
        # two instances of one program are two owners: they stay apart too
        two = P.parse_ss('udp UNCONN 0 0 10.0.0.1:67 0.0.0.0:* users:(("dnsmasq",pid=5,fd=3))\n'
                         'udp UNCONN 0 0 10.0.0.2:67 0.0.0.0:* users:(("dnsmasq",pid=9,fd=3))\n')
        self.assertEqual(sorted(l.pid for l in two), [5, 9])
        # a socket ss can't name never takes the name of a visible one on the same port
        hidden = P.parse_ss('udp UNCONN 0 0 10.0.0.1:67 0.0.0.0:* users:(("dnsmasq",pid=5,fd=3))\n'
                            'udp UNCONN 0 0 10.0.0.2:67 0.0.0.0:*\n')
        self.assertEqual(sorted((l.process, l.address) for l in hidden), [("", "10.0.0.2"), ("dnsmasq", "10.0.0.1")])

    def test_sockets_name_ports_without_root(self):
        from picc.model import what_is
        rows = P.parse_ss(SS_SAMBA_NO_ROOT, merge=False)
        self.assertFalse(any(l.process for l in rows))
        self.assertEqual(len([l for l in rows if l.port == 137]), 2)
        procs, socks = P.parse_sockets(SOCKETS)
        self.assertIn((0, 1007, "nmbd"), procs)
        self.assertIn((0, 1, "systemd"), procs)
        self.assertEqual(socks[("udp", 137, "0.0.0.0")], {0})
        self.assertEqual(socks[("udp", 137, "172.17.0.1")], {0})
        self.assertEqual(socks[("tcp", 20241, "0.0.0.0")], {65532})     # IPv6 "any" reads as 0.0.0.0
        self.assertFalse(any(k[:2] == ("tcp", 41394) for k in socks))  # established, not a listener
        P.guess_programs(rows, procs, socks)
        ls = P.merge_listeners(rows)
        self.assertEqual(len([l for l in ls if l.port == 137]), 1)
        self.assertEqual(next(l for l in ls if l.port == 137).addresses, ["0.0.0.0", "172.17.0.1"])
        got = {(l.proto, l.port): (l.process, l.pid, l.guessed) for l in ls}
        self.assertEqual(got[("udp", 137)], ("nmbd", 1007, True))
        self.assertEqual(got[("udp", 138)], ("nmbd", 1007, True))
        self.assertEqual(got[("tcp", 139)], ("smbd", None, True))   # two smbd processes: pid unknown
        self.assertEqual(next(l for l in rows if l.port == 139).candidates, [1022, 1041])
        self.assertEqual(got[("tcp", 20241)], ("cloudflared", 1688, True))
        self.assertEqual(got[("udp", 38034)], ("cloudflared", 1688, True))   # its own user runs one program
        self.assertEqual(got[("udp", 42219)], ("avahi-daemon", None, True))   # daemon + its helper
        self.assertEqual(got[("udp", 51000)], ("", None, False))    # root's: too many programs to tell
        names = {l.port: what_is(l) for l in ls}
        self.assertEqual(names[137], "Windows names (Samba)")
        self.assertEqual(names[139], "file sharing, old SMB (Samba)")
        self.assertEqual(names[20241], "Cloudflare Tunnel stats")
        self.assertEqual(names[38034], "Cloudflare Tunnel")
        self.assertEqual(names[42219], "mDNS (.local names)")
        self.assertEqual(names[51000], "?")

    def test_dockers_utc_times_are_shown_on_this_machines_clock(self):
        with mock.patch.dict(os.environ, {"TZ": "Europe/Berlin"}):
            time.tzset()
            self.assertEqual(P.local_times("Started: 2026-12-02T21:05:00.123456789Z\nExit code: 0"),
                             "Started: 2026-12-02 22:05:00\nExit code: 0")
            self.assertEqual(P.local_times("Started: 2027-07-01T21:30:00Z"), "Started: 2027-07-01 23:30:00")
            self.assertEqual(P.local_times("Started: 0001-01-01T00:00:00Z"), "Started: 0001-01-01T00:00:00Z")   # never started
        time.tzset()

    def test_owner_from_cgroup(self):
        cid = "a1b2c3d4e5f6" + "0" * 52
        by_id = {"a1b2c3d4e5f6": "pihole"}
        self.assertEqual(P.owner_from_cgroup(f"0::/system.slice/docker-{cid}.scope", by_id), "pihole")
        self.assertEqual(P.owner_from_cgroup(f"12:pids:/docker/{cid}", by_id), "pihole")
        self.assertEqual(P.owner_from_cgroup("0::/system.slice/ssh.service", by_id), "ssh")
        self.assertEqual(P.owner_from_cgroup("0::/user.slice/user-1000.slice/session-3.scope", by_id), "")


if __name__ == "__main__":
    unittest.main()
