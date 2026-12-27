"""🩹 The VPN guard brings Jackett / qBittorrent / FlareSolverr back onto the VPN (vpn.py).

Sonarr's "Connection refused (gluetun:9117)" is Jackett not running inside gluetun's
network: after gluetun is recreated, `docker restart jackett` can't rejoin it.
"""
import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import vpn


def _st(deps, health="healthy", running=True):
    return {"vpn_running": running, "health": health, "vpn": {"ip": "9.9.9.9", "country": "NL"},
            "env_exists": True, "vpn_exists": True, "deps": deps, "home": "1.1.1.1",
            "env": {"VPN_SERVICE_PROVIDER": "surfshark", "VPN_TYPE": "wireguard"}}


STOPPED = {"running": False, "attached": False, "state": "exited"}
FINE = {"running": True, "attached": True, "state": "running"}


class Recreate(unittest.TestCase):
    def setUp(self):
        p = patch.object(vpn.media_host, "on_media", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def test_uses_compose_force_recreate(self):
        calls = []
        with patch.object(vpn, "_run", side_effect=lambda a, *k, **kw: (calls.append(a), (0, ""))[1]):
            ok, _ = vpn._recreate(["jackett"])
        self.assertTrue(ok)
        self.assertEqual(calls, [["docker", "compose", "up", "-d", "--no-deps", "--force-recreate", "jackett"]])

    def test_falls_back_to_docker_restart(self):
        calls = []

        def run(a, *k, **kw):
            calls.append(a)
            return (1, "no configuration file provided") if "compose" in a else (0, "")
        with patch.object(vpn, "_run", side_effect=run):
            ok, why = vpn._recreate(["jackett", "qbittorrent"])
        self.assertTrue(ok)
        self.assertIn(["docker", "restart", "jackett"], calls)
        self.assertIn(["docker", "restart", "qbittorrent"], calls)

    def test_nothing_to_do_runs_nothing(self):
        with patch.object(vpn, "_run", side_effect=AssertionError("should not run")):
            self.assertEqual(vpn._recreate([]), (True, ""))

    def test_after_location_change_stopped_ones_are_recreated_too(self):
        g = {"Id": "newgluetun123456", "Name": "/gluetun", "State": {"Running": True}}
        cs = {"qbittorrent": {"State": {"Running": True}, "HostConfig": {"NetworkMode": "container:newgluetun123456"}},
              "jackett": {"State": {"Running": False}, "HostConfig": {"NetworkMode": "container:oldgluetun999999"}},
              "flaresolverr": {"State": {"Running": True}, "HostConfig": {"NetworkMode": "container:oldgluetun999999"}}}
        with patch.object(vpn, "_inspect", side_effect=lambda n: g if n == vpn.VPN_CTR else cs.get(n)), \
                patch.object(vpn, "_recreate", return_value=(True, "")) as rec:
            done = vpn._restart_dependents(only_detached=True)
        self.assertEqual(sorted(done), ["flaresolverr", "jackett"])
        rec.assert_called_once()


class Heal(unittest.TestCase):
    def test_stopped_jackett_is_recreated(self):
        state = {}
        with patch.object(vpn, "_recreate", return_value=(True, "")) as rec, patch.object(vpn, "_alert_log", None):
            done = vpn.heal(_st({"jackett": STOPPED, "qbittorrent": FINE}), state, 1000.0)
        self.assertEqual(done, ["jackett"])
        rec.assert_called_once_with(["jackett"])
        self.assertEqual(state["healed"], {"jackett": 1000.0})

    def test_not_while_the_vpn_is_down(self):
        with patch.object(vpn, "_recreate", side_effect=AssertionError("VPN down: nothing to join")):
            self.assertEqual(vpn.heal(_st({"jackett": STOPPED}, health="unhealthy"), {}, 1000.0), [])
            self.assertEqual(vpn.heal(_st({"jackett": STOPPED}, running=False), {}, 1000.0), [])

    def test_switch_off(self):
        with patch.object(vpn, "HEAL", False), patch.object(vpn, "_recreate", side_effect=AssertionError):
            self.assertEqual(vpn.heal(_st({"jackett": STOPPED}), {}, 1000.0), [])

    def test_broken_again_soon_is_left_for_the_alert(self):
        state = {"healed": {"jackett": 1000.0}}
        with patch.object(vpn, "_recreate", side_effect=AssertionError("crash loop: don't keep recreating")):
            self.assertEqual(vpn.heal(_st({"jackett": STOPPED}), state, 1000.0 + vpn.HEAL_QUIET - 1), [])
        with patch.object(vpn, "_recreate", return_value=(True, "")), patch.object(vpn, "_alert_log", None):
            self.assertEqual(vpn.heal(_st({"jackett": STOPPED}), state, 1000.0 + vpn.HEAL_QUIET + 1), ["jackett"])

    def test_not_during_a_vpn_change(self):
        with vpn._BUSY, patch.object(vpn, "_recreate", side_effect=AssertionError):
            self.assertEqual(vpn.heal(_st({"jackett": STOPPED}), {}, 1000.0), [])

    def test_stopped_jackett_is_a_problem(self):
        probs = vpn.problems(_st({"jackett": STOPPED}))
        self.assertTrue(any(p.startswith("jackett is stopped") for p in probs))


class Guard(unittest.TestCase):
    def _run(self, statuses, recreate_ok=True, runs=2):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        it = iter(statuses)
        last = [statuses[-1]]

        def status():
            last[0] = next(it, last[0])
            return last[0]
        bot = SimpleNamespace(send_message=AsyncMock())
        ctx = SimpleNamespace(bot=bot, application=None)
        with patch.object(vpn, "STATE_FILE", os.path.join(tmp.name, "s.json")), \
                patch.object(vpn, "env_exists", return_value=True), \
                patch.object(vpn, "status", side_effect=status), \
                patch.object(vpn, "_alert_log", None), patch.object(vpn, "_hermes", None), \
                patch.object(vpn, "_connect_logs", return_value=""), \
                patch.object(vpn, "_recreate", return_value=(recreate_ok, "")) as rec:
            for _ in range(runs):
                asyncio.run(vpn.guard_job(ctx))
        return [c.args[1] for c in bot.send_message.call_args_list], rec

    def test_fixed_quietly(self):
        sent, rec = self._run([_st({"jackett": STOPPED}), _st({"jackett": FINE})])
        rec.assert_called_once_with(["jackett"])
        self.assertEqual(sent, [])

    def test_still_broken_is_reported(self):
        sent, rec = self._run([_st({"jackett": STOPPED})], recreate_ok=False)
        rec.assert_called_once()                            # tried once, then the alert
        self.assertTrue(any("jackett is stopped" in t for t in sent))

    def test_fine_runs_nothing_extra(self):
        sent, rec = self._run([_st({"jackett": FINE, "qbittorrent": FINE})])
        rec.assert_not_called()
        self.assertEqual(sent, [])


class Parked(unittest.TestCase):
    """A container that is off on purpose (/schedule, name=manual) is not the guard's business."""

    def test_parked_container_is_left_out(self):
        import scheduler
        with patch.object(vpn, "DEPENDENTS", ["qbittorrent", "jackett"]), \
             patch.object(scheduler, "SCHEDULE", {"qbittorrent": []}), \
             patch.dict(scheduler._state, {"enabled": True, "manual": []}):
            self.assertEqual(vpn._dependents(), ["jackett"])
            scheduler._state["manual"] = ["qbittorrent"]      # started from the bot: watched again
            self.assertEqual(vpn._dependents(), ["qbittorrent", "jackett"])


class StateFile(unittest.TestCase):
    def test_a_power_cut_while_saving_keeps_the_old_state(self):
        with tempfile.TemporaryDirectory() as d, patch.object(vpn, "STATE_FILE", os.path.join(d, "vpn_state.json")):
            vpn._save({"alerted": 1})
            real = open

            class Cut:
                """The write stops half-way."""
                def __init__(self, fh): self.fh = fh
                def __enter__(self): return self
                def __exit__(self, *_a): self.fh.close()
                def write(self, text):
                    self.fh.write(text[:3])
                    raise OSError("power cut")
            with patch("builtins.open", side_effect=lambda p, mode="r", **k:
                       Cut(real(p, mode, **k)) if "w" in mode else real(p, mode, **k)):
                vpn._save({"alerted": 2, "count": 3})
            self.assertEqual(vpn._load(), {"alerted": 1})
            vpn._save({"alerted": 2})
            self.assertEqual(vpn._load(), {"alerted": 2})


if __name__ == "__main__":
    unittest.main()
