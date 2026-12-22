# Draft issue for qdm12/gluetun

Open at https://github.com/qdm12/gluetun/issues/new/choose (Bug report), paste the
title and body below. Nothing in here is secret: no keys, no IPs outside Docker's own
private ranges.

---

**Title:** `latest` (2026-11-12) exits with "default route not found: in 4 route(s)" on aarch64 / kernel 6.18; v3.41.3 works

## Is this urgent?

No. Pinning `v3.41.3` works around it.

## What are you using?

- Host: Raspberry Pi 4 Model B (aarch64), Debian 13 (trixie), kernel `6.18.34+rpt-rpi-v8`
- Docker `29.6.1` (API 1.55), Docker Compose `v5.3.1`, cgroup v2 (systemd driver), overlayfs
- Gluetun image: `qmcgaw/gluetun:latest`, built `2026-11-12T04:18:38Z`, commit `450ce09`
  (digest `sha256:cbafe0945d0fe5a3c55ca64d43a85c5db270458f4c645ee65797b527f6f57a64`)
- VPN: Surfshark, WireGuard (`VPN_SERVICE_PROVIDER=surfshark`, `VPN_TYPE=wireguard`,
  plus `WIREGUARD_PRIVATE_KEY`, `WIREGUARD_ADDRESSES`, `SERVER_COUNTRIES`,
  `FIREWALL_OUTBOUND_SUBNETS`)
- Network: default Compose bridge network (`172.19.0.0/16`, gateway `172.19.0.1`),
  IPv6 off on that network

## What is the problem?

With `latest`, gluetun stops right after the startup banner, before any VPN setup,
and Docker restarts it in a loop:

```
Running version latest built on 2026-11-12T04:18:38.891Z (commit 450ce09) on Linux 6.18.34+rpt-rpi-v8 (aarch64)
...
2026-11-16T22:45:49Z ERROR default route not found: in 4 route(s)
2026-11-16T22:45:49Z INFO Shutdown successful
```

The container network does have a normal IPv4 default route. A plain container on the
same network:

```
$ docker run --rm --network qbittorrent_default alpine ip route
default via 172.19.0.1 dev eth0
172.19.0.0/16 dev eth0 scope link  src 172.19.0.3
```

With the same network and the same env file, `qmcgaw/gluetun:v3.41.3` finds it and
connects:

```
INFO [routing] default route found: interface eth0, gateway 172.19.0.1, assigned IP 172.19.0.3 and family v4
INFO [routing] local ethernet link found: eth0
INFO [routing] local ipnet found: 172.19.0.0/16
...
INFO [wireguard] Wireguard setup is complete.
```

So it looks like a regression in how `latest` reads the routing table (netlink route
listing / filtering) on this kernel, not a Docker networking problem. "4 route(s)"
suggests it does see the routes but none passes the default-route check.

## Steps to reproduce

1. On the host above, use the compose below with a valid Surfshark WireGuard `vpn.env`.
2. `docker compose up -d gluetun` with `image: qmcgaw/gluetun:latest`: crash loop with the error above.
3. Change to `image: qmcgaw/gluetun:v3.41.3`, `docker compose up -d gluetun`: healthy, VPN up.

## Compose

```yaml
services:
  gluetun:
    image: qmcgaw/gluetun:latest   # v3.41.3 works
    container_name: gluetun
    cap_add:
      - NET_ADMIN
    devices:
      - /dev/net/tun:/dev/net/tun
    env_file:
      - ./vpn.env
    environment:
      TZ: Etc/UTC
    volumes:
      - ./gluetun:/gluetun
    ports:
      - 8080:8080
      - 9117:9117
      - 8191:8191
    restart: unless-stopped
```

## Extra info

Routing tables inside the working v3.41.3 container, for comparison (WireGuard up):

```
default dev tun0 table 51820
192.168.1.0/24 via 172.19.0.1 dev eth0 table 199
default via 172.19.0.1 dev eth0 table 200
default via 172.19.0.1 dev eth0
172.19.0.0/16 dev eth0 proto kernel scope link src 172.19.0.2
```

I can test a debug build or run with `LOG_LEVEL=debug` on `latest` if that helps.

---

## After posting (for us)

- Put the issue link here: 
- When a fixed release is out, change `image:` in `qbittorrent/docker-compose.yml`
  to that version and run `cd qbittorrent && docker compose up -d gluetun`, then re-attach
  Jackett/FlareSolverr (`docker compose up -d --no-deps --force-recreate jackett flaresolverr`
  in the repo root) so they join the new gluetun container.
