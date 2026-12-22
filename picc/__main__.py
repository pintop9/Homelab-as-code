"""Entry point: `python3 -m picc [--demo] [--refresh SECONDS]`."""
from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="picc", description="Pi Command Center: one screen for the Pi's "
                                 "health, containers, services, scheduled jobs, open ports, Pi-hole and storage. Actions "
                                 "always ask before they run.")
    ap.add_argument("--demo", action="store_true", help="show made-up data (try it on any computer)")
    ap.add_argument("--refresh", type=float, default=5.0, metavar="SECONDS",
                    help="how often to refresh (default 5)")
    ap.add_argument("--read-only", action="store_true",
                    help="look only: hide every action that changes something (logs still work)")
    ap.add_argument("--timeout", type=float, default=20.0, metavar="SECONDS",
                    help="how long one read may take before picc shows the last good data (default 20)")
    ap.add_argument("--pi", metavar="USER@HOST",
                    help="run on the PC and drive the Pi over SSH, e.g. --pi pi@192.168.1.20 (or set "
                         "PICC_PI in ~/.config/picc/picc.env). Shows what's wrong when the Pi is down.")
    ap.add_argument("--local", action="store_true", help="ignore PICC_PI and look at this machine")
    args = ap.parse_args(argv)
    if args.refresh < 1:
        ap.error("--refresh must be at least 1 second")
    if args.timeout < 1:
        ap.error("--timeout must be at least 1 second")

    try:
        from .app import CommandCenter
    except ImportError as e:
        print(f"picc needs the 'textual' package ({e}).\n"
              "Install it with: picc/install.sh   (or: pip install -r picc/requirements.txt)", file=sys.stderr)
        return 1
    if args.demo:
        from .demo import DemoSource
        from .pihole import DemoPihole
        from .storage import DemoStorage
        source, pihole, storage = DemoSource(), DemoPihole(), DemoStorage()
        remote = None
    else:
        from .pihole import PiholeSource
        from .remote import SSHRunner, configured_host
        from .source import LiveSource, LocalRunner
        from .storage import StorageSource
        host = "" if args.local else (args.pi or configured_host())
        runner = SSHRunner(host) if host else LocalRunner()
        remote = runner if host else None
        source = LiveSource(runner, timeout=args.timeout)
        pihole = PiholeSource(runner)
        storage = StorageSource(runner)
    CommandCenter(source, refresh_s=args.refresh, read_only=args.read_only, pihole=pihole, storage=storage,
                  remote=remote).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
