# pi-stack Helm chart

`docker-compose.yml` for Kubernetes (k3s, minikube, any cluster ≥ 1.29), with the **same roles**
as `./install.sh`. Same images, host folders, ports and memory/CPU limits. CI checks that this
chart and the compose file stay in sync (`ci/check-compose-sync.py`).

| Role (`roles.*`) | Pods | compose profile |
|---|---|---|
| `mediaServer` | plex, jellyfin, kometa (host network, like compose) | `media` |
| `remote` (+ mediaServer) | cloudflared (host network → `localhost:8096`) | `remote` |
| `watchSync` (+ mediaServer) | watchsync: watched + resume position Jellyfin ⇄ Plex (host network, Secret `watchsync-env` from `watchsync/watchsync.env`) | `watchsync` |
| `downloader` | sonarr, radarr, bazarr **+ the VPN pod** | `downloader` |
| `vpn` | **vpn pod**: gluetun (+ qbittorrent, jackett, flaresolverr when downloader is on) | `vpn` |
| `dns` | pihole | `dns` |
| `aiMemory` | kagent-db (Hermes's memory: Postgres + pgvector, Secret `kagent-db-env` from `kagentdb/db.env`) | `hermes` |

Not in the chart: **watchtower** and its **socket-proxy** (pin image tags instead), the **monitoring** role
(Grafana, VictoriaMetrics, node-exporter, docker-stats: a cluster uses kube-prometheus-stack), the **agent** role
(gsbot + auto-update are systemd services on the host), and **ai-agent** (Hermes: `hermes/`).

## How compose maps to Kubernetes

| compose | here |
|---|---|
| `network_mode: service:gluetun` | the app is a container **in gluetun's pod** (same network, same kill switch) |
| `depends_on: gluetun: service_healthy` | gluetun is a **native sidecar** (initContainer, `restartPolicy: Always`): the others start only after its startupProbe (gluetun's healthcheck) passes |
| `network_mode: host` | `hostNetwork: true` |
| `ports: 8080:8080` | `hostPort` on the node (`global.hostPorts: true`) + a ClusterIP Service with the same name (`http://qbittorrent:8080` works inside the cluster) |
| `- /storage:/media:ro,rslave` | hostPath + `mountPropagation: HostToContainer` + `readOnly: true` |
| `cap_drop` | `securityContext.capabilities.drop` |
| `env_file: qbittorrent/vpn.env` | Secret `vpn-env` (`envFrom`) |
| `mem_reservation` / `mem_limit` / `cpus` | `resources.requests.memory` / `limits.memory` / `limits.cpu` |
| `qbittorrent/custom-cont-init.d` | ConfigMap from `files/10-pool-links.sh` (qBittorrent, Sonarr, Radarr, Bazarr) |

## Install

```bash
kubectl create namespace media
kubectl -n media create secret generic vpn-env --from-env-file=qbittorrent/vpn.env              # vpn/downloader
kubectl -n media create secret generic cloudflared-token --from-env-file=cloudflared/tunnel.env # remote
kubectl -n media create secret generic watchsync-env --from-env-file=watchsync/watchsync.env    # watchSync
helm upgrade --install media helm/pi-stack -n media \
  --set roles.mediaServer=true --set roles.downloader=true --set roles.dns=true \
  --set global.nodeSelector."kubernetes\.io/hostname"=mediapc
```

On the mini PC with Intel Quick Sync: `--set apps.jellyfin.gpu=true --set apps.plex.gpu=true`.

Gluetun inside Kubernetes: its firewall must let the cluster in and out. `vpn.inputPorts` and
`vpn.clusterSubnets` (pod + service CIDR, k3s defaults) do that; adjust `vpn.clusterSubnets` for
other clusters (`kubectl cluster-info dump | grep -m1 -E 'cluster-cidr|service-cluster-ip-range'`).

## Check locally

```bash
python3 helm/pi-stack/ci/check-compose-sync.py
helm lint helm/pi-stack --set roles.mediaServer=true,roles.downloader=true,roles.dns=true,roles.remote=true
helm template t helm/pi-stack --set roles.downloader=true | less
```
