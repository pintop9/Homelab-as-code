"""ssh_run's approval gate in server.py: classify() sorts a command into readonly (runs at once),
needs_approval (held until ssh_confirm, which the owner approves) or blocked (never runs); ssh_confirm only
runs a held command once, with the same host and command. Run from hermes/ssh-mcp:
python -m unittest discover -s tests"""
import asyncio
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402

READONLY = [
    "df -h", "cat /var/log/syslog | tail -n 20", "systemctl status plex --no-pager",
    "journalctl -u smbd -n 50 --no-pager", "docker ps -a", "docker logs --tail 50 plex 2>&1",
    "docker inspect -f '{{.State.Status}}' plex", "ls -la /storage 2>/dev/null", "free -h; uptime",
    "ip -brief addr", "timeout 5 ls /storage", "docker compose ps", "dmesg -T | grep -i usb",
    "vcgencmd measure_temp", "ps aux | grep plex | head", "find /var/log -name '*.gz' -size +10M",
    "docker stats --no-stream", "mount", "docker network ls", "grep -i error /var/log/syslog",
    "/usr/bin/df -h", "/bin/cat /var/log/syslog", "cat /var/log/*.log",
    "date", "hostname", "systemctl --failed", "systemctl --failed --no-pager", "ip -4 addr show",
    "docker inspect --format '{{.State.Status}}' plex", "docker inspect -f '{{.State.Status}} {{.RestartCount}} {{json .State.Health}}' plex", "ls 2>&1 | head", "systemctl list-units --type=service", "systemctl status plex -n 50 --no-pager", "systemctl show plex -p ActiveState",
    "grep reboot /var/log/syslog", "echo shutdown", "docker compose logs --tail 50 plex", "docker container stats --no-stream",
    "tail -n 50 /var/log/syslog", "ping -c 3 1.1.1.1", "ping -c3 -W 1 1.1.1.1", "vmstat", "vmstat 1 5", "iostat -x 1 3", "free -h", "w", "journalctl -u smbd -n 20 --no-pager", "find /var/log -name '*.gz'", "ls /var/log/nginx",
]
NEEDS_APPROVAL = [
    "docker restart plex", "sudo mount -a", "rm /tmp/x", "echo hi > /etc/motd", "apt install htop",
    "sudo apt-get install -y htop", "systemctl restart smbd", "docker image prune -f",
    "find /tmp -name x -delete", "ls; rm -rf /tmp/x", "ls\nrm x", "echo $(rm x)", "docker logs -f plex",
    "tee /etc/x", "ip route add 1.2.3.0/24 via 10.0.0.1", "journalctl --vacuum-size=100M", "kill 123",
    "sed -i s/a/b/ f", "docker compose up -d", "docker stats", "sleep 100 &", "chmod 777 /storage",
    "mount /dev/sda1 /mnt", "docker exec plex ls", "env rm x", "dmesg -c",
    # reads that can reach secrets
    "docker inspect gluetun", "docker container inspect gluetun", "grep -ri password /opt",
    # a program at another path is not the system's cat / ls
    "/tmp/cat x", "./ls", "/usr/bin/sudo ls",
    # a file outside the logs and the repo (test_secret_reads.py has the rest)
    "sort -rn x", "uniq -c x",
    # globs or variables that could reach a secret file
    "cat /home/pi/homelab-as-code/config/kometa/*",
    "cat /opt/.$X", "cat /sec?ets/x",
    # flags or arguments that make a read-only tool write
    "sort -oFILE x", "sort -no out x", "find / -fprint0 out", "uniq in out", "tree -o out", "date -s 2020-01-01",
    "ss -K dst 1.2.3.4", "hostname newname", "ip -batch cmds.txt", "ip -b cmds.txt", "ip -force -br a", "sort --compress-program=sh x",
    # second Pi review
    "ip -4 netns exec ns rm -rf /x", "ip netns exec ns ls", "cat x >& /etc/foo", "cat x |& sudo tee /etc/y",
    "systemctl --failed restart plex", "systemctl -H host status",
    "docker -H x ps", "cat x <<< y", "sh -c 'ls'", "echo a#; rm -rf /tmp/x", "ls x#; docker restart plex", "ls # comment", "systemctl -p status restart plex", "systemctl -n 5 status", "systemctl --state failed restart x",
    # third Pi review: streams that never end
    "docker compose logs -f", "docker container logs -f plex", "docker logs -ft plex", "docker container stats",
    "journalctl -f", "journalctl --follow", "journalctl -fu smbd", "tail -f /var/log/syslog", "tail -F x",
    "tail --follow=name x", "dmesg -w",
    # fourth Pi review
    "grep -d recurse TOKEN /opt", "grep --directories=recurse x /opt", "docker inspect -f '{{.Config.Env}}' gluetun",
    "docker inspect -f '{{json .}}' gluetun", "docker inspect --format='{{range .Config.Env}}{{.}}{{end}}' x",
    "docker inspect -f '{{index . \"Config\"}}' x",
    # fifth Pi review
    "docker compose -p ps exec plex sh -c 'rm x'", "docker compose -f ps down", "docker container --x ls",
    "ping 1.1.1.1", "vmstat 1", "iostat -x 2", "free -s 1", "lsof -r 1",
    # the ssh playbook's fail2ban fix
    "printf '[DEFAULT]\\nignoreip = 127.0.0.1/8 ::1 192.168.1.0/24\\n' | sudo -n tee /etc/fail2ban/jail.d/lan.conf"
    " && sudo -n systemctl restart fail2ban",
]
BLOCKED = [
    "sudo reboot", "reboot", "rm -rf /", "rm -rf /*", "cat /opt/media/.env", "cat vpn.env",
    "cat /home/pi/homelab-as-code/scripts/gsbot/.env", "cat cloudflared/tunnel.env", "cat config/kometa/config.yml",
    "tail /x/*.env", "cat ~/.ssh/id_ed25519", "cat /secrets/known_hosts", "cat /proc/1/environ",
    "dd if=/dev/zero of=/dev/sda", "mkfs.ext4 /dev/sda1", "sudo systemctl reboot", "docker system prune -a -f",
    "docker volume rm x", "iptables -F", "sudo fsck /dev/sda1", "ls && shutdown now", "",
    "/usr/bin/sudo reboot", "/sbin/reboot", "env reboot",
    "sudo -n reboot", "sudo -n dd if=/dev/zero of=/dev/sda", "sudo -n fsck /dev/sda1", "sudo -n shutdown now",
    "sudo -n -u root reboot", "nice -n 5 reboot", "sudo -u root reboot", "env A=1 reboot", "timeout -s KILL 5 reboot", "sh -c 'dd if=/dev/zero of=/dev/sda'",
    "bash -c 'sudo reboot'", "nice -n 5 shutdown now", "xargs reboot", "sudo -E -u root /sbin/reboot",
    "cat /mnt/HDD/appdata/sonarr/config/config.xml", "grep ApiKey /mnt/HDD/appdata/radarr/config/config.xml",
    "cat /qbittorrent/appdata/qBittorrent/qBittorrent.conf", "cat /etc/pihole/pihole.toml", "cat /etc/pihole/setupVars.conf",
    # globs and braces that could be a login or .env file
    "cat /opt/media/.e*", "cat /etc/sha*ow", "cat /mnt/HDD/appdata/sonarr/config/conf*.xml", "cat ~/.ssh/id_ed2551*", "cat ~/.ssh/id_{ed25519,rsa}",
    "cat .{e,}nv", "sort -f .{e,}nv", "grep -f .{e,}nv x", "cat --format=.{e,}nv", "docker ps; sort -f .{e,}nv",
    # a whole folder with a login file somewhere in it (test_secret_reads.py has the rest)
    "grep -r TOKEN /home/pi", "rgrep x /",
    "cat /opt/media/.e''nv", "cat /opt/media/.e\\nv", "cat 'vpn.env'",
]


def run(coro):
    return asyncio.run(coro)


class Classify(unittest.TestCase):
    def check(self, want, cmds):
        for c in cmds:
            with self.subTest(command=c):
                self.assertEqual(server.classify(c)[0], want)

    def test_readonly(self):
        self.check("readonly", READONLY)

    def test_needs_approval(self):
        self.check("needs_approval", NEEDS_APPROVAL)

    def test_blocked(self):
        self.check("blocked", BLOCKED)


class Flow(unittest.TestCase):
    def setUp(self):
        server.PENDING.clear()
        self.ran = []

        async def fake_run_on(host, command, timeout, full=False):
            self.ran.append(command)
            return f"$ {command}\n[exit 0]\nOPENVPN_PASSWORD=hunter22 VPN_PASS=hunter33 <ApiKey>hunter44</ApiKey> ok"

        p1 = patch.object(server, "run_on", fake_run_on)
        p2 = patch.object(server, "load_hosts", lambda: {"pi": {}})
        p1.start(), p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

    def test_readonly_runs_at_once_and_is_redacted(self):
        out = run(server.ssh_run("pi", "df -h", "look"))
        self.assertEqual(self.ran, ["df -h"])
        self.assertIn("OPENVPN_PASSWORD=[REDACTED]", out)
        self.assertNotIn("hunter22", out)
        self.assertNotIn("hunter33", out)
        self.assertNotIn("hunter44", out)

    def test_blocked_never_runs(self):
        out = run(server.ssh_run("pi", "sudo reboot", "x"))
        self.assertTrue(out.startswith("BLOCKED"))
        self.assertEqual(self.ran, [])

    def test_held_then_confirmed_once(self):
        out = run(server.ssh_run("pi", "docker restart plex", "stuck"))
        self.assertIn("HELD", out)
        self.assertEqual(self.ran, [])
        rid = out.split("request_id: ")[1].split()[0]
        bad = run(server.ssh_confirm(rid, "pi", "docker restart sonarr"))
        self.assertIn("don't match", bad)
        self.assertEqual(self.ran, [])
        run(server.ssh_confirm(f" {rid} ", "pi", "docker  restart plex", "stuck"))
        self.assertEqual(self.ran, ["docker restart plex"])
        again = run(server.ssh_confirm(rid, "pi", "docker restart plex"))
        self.assertIn("unknown or expired", again)
        self.assertEqual(len(self.ran), 1)

    def test_expired_request(self):
        out = run(server.ssh_run("pi", "docker restart plex", "stuck"))
        rid = out.split("request_id: ")[1].split()[0]
        server.PENDING[rid]["created"] -= server.PENDING_TTL + 1
        self.assertIn("unknown or expired", run(server.ssh_confirm(rid, "pi", "docker restart plex")))
        self.assertEqual(self.ran, [])

    def test_unknown_host_is_not_held(self):
        with patch.object(server, "load_hosts", lambda: {}):
            run(server.ssh_run("nope", "docker restart plex", "x"))
        self.assertEqual(server.PENDING, {})


if __name__ == "__main__":
    unittest.main()
