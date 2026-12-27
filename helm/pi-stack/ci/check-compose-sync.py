#!/usr/bin/env python3
"""Check that helm/pi-stack/values.yaml still matches docker-compose.yml.

Per service: present in both, same image, same role, same host folders → container
paths (read-only where compose says :ro), same ports, same memory limit, a probe where compose
has a healthcheck, allowPrivilegeEscalation off where compose has no-new-privileges, and the
same dropped capabilities. Exits 1 with a list of differences.
Run from the repo root:  python3 helm/pi-stack/ci/check-compose-sync.py
"""
import re
import sys

import yaml

PROFILE_TO_ROLE = {"media": "mediaServer", "remote": "remote", "downloader": "downloader",
                   "vpn": "vpn", "dns": "dns", "hermes": "aiMemory",
                   "watchsync": "watchSync"}
# Monitoring is Docker-specific (it reads Docker's API); a cluster uses kube-prometheus-stack.
NOT_IN_CHART = {"victoriametrics", "grafana", "node-exporter", "docker-stats", "socket-proxy-ro", "ci-runners", "seedbox-exporter",
                "uplink-exporter", "status-page"}
# compose paths the chart replaces on purpose (relative to the repo → emptyDir / ConfigMap)
RELATIVE_OK = {("gluetun", "/gluetun"), ("qbittorrent", "/custom-cont-init.d"), ("sonarr", "/custom-cont-init.d"),
               ("radarr", "/custom-cont-init.d"), ("bazarr", "/custom-cont-init.d")}


def mem_bytes(v) -> int:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([a-zA-Z]*)", str(v).strip())
    if not m:
        return -1
    n, unit = float(m.group(1)), m.group(2).lower()
    mult = {"": 1, "b": 1, "k": 1024, "ki": 1024, "m": 1024**2, "mi": 1024**2, "g": 1024**3, "gi": 1024**3}
    return int(n * mult.get(unit, -1))


def main() -> int:
    compose = yaml.safe_load(open("docker-compose.yml"))["services"]
    values = yaml.safe_load(open("helm/pi-stack/values.yaml"))
    apps = values["apps"]
    errors = []

    want = set(compose) - NOT_IN_CHART
    for missing in sorted(want - set(apps)):
        errors.append(f"{missing}: in docker-compose.yml but not in values.yaml apps")
    for extra in sorted(set(apps) - want):
        errors.append(f"{extra}: in values.yaml apps but not in docker-compose.yml")

    for name in sorted(want & set(apps)):
        c, a = compose[name], apps[name]
        if c.get("image") != a.get("image"):
            errors.append(f"{name}: image {c.get('image')} (compose) ≠ {a.get('image')} (chart)")
        profiles = c.get("profiles") or []
        role = PROFILE_TO_ROLE.get(profiles[0]) if profiles else None
        if role != a.get("role"):
            errors.append(f"{name}: role {role} (compose profile {profiles}) ≠ {a.get('role')} (chart)")
        if (c.get("network_mode") == "host") != bool(a.get("hostNetwork")):
            errors.append(f"{name}: host network differs")
        if (str(c.get("network_mode", "")).startswith("service:gluetun")) != bool(a.get("vpnPod")):
            errors.append(f"{name}: behind the VPN in one but not the other")

        cv = set()
        for v in c.get("volumes") or []:
            parts = str(v).split(":")
            src, dst = parts[0], parts[1]
            if src.startswith("."):
                if (name, dst) not in RELATIVE_OK:
                    errors.append(f"{name}: relative compose volume {v} has no chart equivalent")
                continue
            if src == "/var/run/docker.sock":
                continue
            opts = parts[2].split(",") if len(parts) > 2 else []
            cv.add((src, dst, "rslave" in opts, "ro" in opts))
        av = {(v["hostPath"], v["mountPath"], v.get("propagation") == "HostToContainer", bool(v.get("readOnly")))
              for v in a.get("volumes") or []}
        for x in sorted(cv - av):
            errors.append(f"{name}: compose folder {x[0]} → {x[1]}{' (rslave)' if x[2] else ''}"
                          f"{' (read-only)' if x[3] else ''} missing in chart")
        for x in sorted(av - cv):
            errors.append(f"{name}: chart folder {x[0]} → {x[1]} not in compose")

        # ports: compose publishes VPN members' ports on gluetun
        cports = set()
        src = compose["gluetun"] if a.get("vpnPod") else c
        for p in src.get("ports") or []:
            m = re.match(r"(?:[\d.]+:)?(\d+):(\d+)(?:/(\w+))?", str(p))
            if m:
                cports.add((int(m.group(2)), (m.group(3) or "tcp").upper()))
        aports = {(p["port"], p.get("protocol", "TCP").upper()) for p in a.get("ports") or []}
        if name == "gluetun":   # compose: gluetun publishes them; chart: each VPN-pod app declares its own
            aports = {(p["port"], p.get("protocol", "TCP").upper())
                      for m in apps.values() if m.get("vpnPod") for p in m.get("ports") or []}
        if a.get("vpnPod"):
            cports &= aports or cports           # gluetun publishes all members' ports: compare only this app's
            if not aports and cports:
                errors.append(f"{name}: ports missing in chart")
        elif cports != aports:
            errors.append(f"{name}: ports {sorted(cports)} (compose) ≠ {sorted(aports)} (chart)")

        # hardening (gluetun's probes and securityContext are fixed in its template)
        if name != "gluetun":
            if bool(c.get("healthcheck")) != bool(a.get("probe")):
                errors.append(f"{name}: compose {'has' if c.get('healthcheck') else 'has no'} healthcheck, "
                              f"chart {'has' if a.get('probe') else 'has no'} probe")
            nnp = any(str(o).replace(" ", "") in ("no-new-privileges", "no-new-privileges:true")
                      for o in c.get("security_opt") or [])
            if nnp == bool(a.get("allowPrivilegeEscalation")):
                errors.append(f"{name}: compose no-new-privileges {'on' if nnp else 'off'}, "
                              f"chart allowPrivilegeEscalation {bool(a.get('allowPrivilegeEscalation'))}")
            cdrop, adrop = set(c.get("cap_drop") or []), set(a.get("capDrop") or [])
            if cdrop != adrop:
                errors.append(f"{name}: cap_drop {sorted(cdrop)} (compose) ≠ capDrop {sorted(adrop)} (chart)")

        limit = ((a.get("resources") or {}).get("limits") or {}).get("memory")
        if c.get("mem_limit") and mem_bytes(c["mem_limit"]) != mem_bytes(limit):
            errors.append(f"{name}: memory limit {c['mem_limit']} (compose) ≠ {limit} (chart)")

    script_a = open("qbittorrent/custom-cont-init.d/10-pool-links.sh").read()
    script_b = open("helm/pi-stack/files/10-pool-links.sh").read()
    if script_a != script_b:
        errors.append("helm/pi-stack/files/10-pool-links.sh differs from qbittorrent/custom-cont-init.d/ (copy it)")

    if errors:
        print("✘ helm/pi-stack is out of sync with docker-compose.yml:")
        print("\n".join(f"  • {e}" for e in errors))
        return 1
    print(f"✔ helm/pi-stack matches docker-compose.yml ({len(want)} services; monitoring excluded)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
