# Pi deployment runbook

This is the operator guide for putting a repository change on the Raspberry Pi and recovering
when it does not behave. Start with [the live data flow](HOW_IT_WORKS.md#8-auto-update-github--pi-on-merge-with-a-5-minute-fallback)
if the deployment terminology is unfamiliar.

## Normal deployment

Push or merge to `main`. The normal path is:

```mermaid
flowchart LR
    merge["Merge to main"] --> workflow["GitHub Actions sends a signed request"]
    workflow --> receiver["pi-github-webhook on the Pi"]
    receiver --> deploy["scripts/pi-deploy.sh"]
    deploy --> verify["Deploy health check"]
    verify --> running["Services remain healthy"]
    verify --> rollback["Return to the previous commit"]
```

The webhook receiver is on the Pi at `127.0.0.1:8766`. GitHub reaches it through the public
Cloudflare Tunnel route and an HMAC signature. The receiver is not a shell endpoint: it only
starts `scripts/pi-deploy.sh`.

If a push, tunnel, or GitHub notification is missed, the receiver checks `origin/main` roughly
every 5 minutes and deploys when the Pi is behind. It also finishes a deploy that was cut off after its
pull (a power cut): the code is then at `main` but `~/.local/state/pi-deploy-applied` isn't. That takes
two checks in a row, so a deploy you run by hand isn't doubled. It is safe to leave both paths enabled.

## Before a merge

Use these checks on the change branch:

```bash
git diff --stat origin/main...HEAD
python3 -m unittest discover -s scripts/tests -t .
python3 helm/pi-stack/ci/check-compose-sync.py
python3 -m unittest discover -s picc/tests -t .
```

Changes to `docker-compose.yml` must keep `helm/pi-stack/values.yaml` synchronized. Use the
repository's workflow checks for bot, Pi-hole, and Compose changes; the deploy also repeats
its critical checks before applying protected configuration.

Do not merge a `.env`, private key, VPN credential, token, or other secret into the repository.
The runtime files live only on the Pi and are listed in the repository secret policy.

## Watch a deployment

After merging:

```bash
# On the Pi
journalctl -u pi-github-webhook -n 100 -f
journalctl -u gsbot -n 50 -f
docker compose ps
```

Useful checks:

| Check | Command |
|---|---|
| Repository state and dirty files | `cd ~/homelab-as-code && git status --short --branch` |
| Local deployed commit | `git rev-parse --short HEAD` |
| Available commit on GitHub | `git ls-remote origin refs/heads/main` |
| Receiver health | `curl -fsS http://127.0.0.1:8766/health` |
| Receiver status | `systemctl status pi-github-webhook --no-pager` |
| Container state | `docker compose ps` |
| Container log | `docker logs <container> --tail 100` |
| Bot state | `systemctl status gsbot --no-pager` |

The bot's `🚀` message summarizes the commit and changed files. Telegram `🚀❌` is a deploy
failure; the same error is suppressed for 6 hours unless it changes.

## Run a deployment manually

First remove tracked local edits or commit/stash them. The deploy refuses to overwrite tracked
files, but it does not need a clean checkout for ignored secrets and machine-specific overrides.

```bash
cd ~/homelab-as-code
git status --short --untracked-files=no
bash scripts/pi-deploy.sh
```

Exit codes from `pi-deploy.sh` are:

| Code | Meaning |
|---|---|
| `0` | Up to date or deployed successfully |
| `1` | A deploy gate or apply step failed |
| `3` | A commit is waiting because a health check rejected it |
| `4` | GitHub couldn't be reached in time (the download is cut off after `PI_DEPLOY_FETCH_SECONDS`, default 120); or another deploy was still running after 15 minutes of waiting (`PI_DEPLOY_LOCK_SECONDS`); nothing changed, retried at the next 5-minute check |

For a rejected commit, find out what failed before retrying the same commit:

```bash
journalctl -u pi-github-webhook -n 150 --no-pager
docker compose ps
bash scripts/safe-update.sh --status
```

If the commit is intentionally being forced after diagnosis, temporarily disable health rollback:

```bash
PI_DEPLOY_HEALTH=off bash scripts/pi-deploy.sh
```

This bypass is for a deliberate re-test. It does not make a bad service healthy, and it allows
the rejected commit to run again.

### Time limits

A stuck deploy ends by itself. Defaults are shown; the environment variables change them:

| Setting | What it limits | Default |
|---|---|---|
| `PI_DEPLOY_FETCH_SECONDS` | The download from GitHub | `120` |
| `PI_DEPLOY_UP_SECONDS` | Each `docker compose up` | `1200` (20 min) |
| `PI_DEPLOY_LOCK_SECONDS` | Waiting for another deploy to finish | `900` (15 min) |
| `PI_DEPLOY_MAX_SECONDS` | A whole deploy, as the webhook counts it | `2700` (45 min) |

## Deployment health and rollback

`scripts/deploy_health.py` snapshots the containers and bot that were running before the deploy.
After an update it watches the same services for up to 3 minutes. If a previously running service
is gone, crash-looping, unhealthy, or the bot is down or only in its rescue mode, `pi-deploy.sh` restores the previous commit,
restarts the old definition, and records the new commit as rejected.

A service that the update itself takes out of `docker-compose.yml` doesn't count: its container is
removed and the deploy goes on. If either version's service list can't be read, nothing is excused.

A changed Python file of the status page or an exporter (`monitoring/`) restarts only that container
during the deploy, since it keeps the old file until restarted. The same watch then covers it.

Configure the behavior in the Pi's `.env`:

| Setting | Values | Default |
|---|---|---|
| `PI_DEPLOY_HEALTH` | `on`, `report`, `off` | `on` |
| `PI_DEPLOY_HEALTH_WAIT` | Watch seconds | `180` |
| `PI_DEPLOY_HEALTH_IGNORE` | Comma-separated container names | unset |
| `PI_DEPLOY_HEALTH_BUSY_LOAD` | Load average per core that counts as busy | `3` |
| `PI_DEPLOY_HEALTH_BUSY_WAIT` | Extra seconds to wait for a busy Pi to calm down | `600` |
| `PI_DEPLOY_ISSUE` | `on`, `off`: a GitHub issue for each rollback | `on` |

- `on` warns and rolls back.
- `report` warns but leaves the deployed commit in place.
- `off` disables automatic rollback and allows a previously rejected commit to retry.
- A rollback opens one GitHub issue with what broke (`scripts/rollback_issue.py`), without passwords, addresses or
  media paths. It closes once that commit or a newer one passes the health check.
- A new issue can also start a cloud Claude, once, to find the cause. Off until you
  set it up.

<details>
<summary><b>Details</b></summary>

- On a busy Pi, a health check that only timed out is not counted as broken. The check waits for the
  load to drop, then decides. If the Pi stays busy, the update stays, the message names what couldn't be
  checked, and the commit isn't recorded as good.
- A crashing, stopped or restart-looping container still rolls back, busy or not.

</details>

### Pi-hole check

After the health check, `scripts/pihole_check.py` compares Pi-hole with a snapshot taken before the
update: it answers DNS (127.0.0.1 and the LAN address), a normal site resolves, an ad domain from
gravity is blocked, and every list in `config/pihole/adlists.txt` is loaded in gravity. It only reads
(DNS lookups and a read-only `gravity.db`).

- Worked before and broke, on an update that touched the containers or swapped Pi-hole: rolled back
  like the health check, Pi-hole included (exit `3`).
- Broke on an update that didn't touch them, or wasn't right before either (a list that never
  loaded, blocking switched off, internet down): a Telegram alert, at most once every 6 hours, then
  ✅ when it's fixed. Nothing is rolled back.
- A check that can't run (Docker unreadable) never blocks a deploy.

| Setting | Values | Default |
|---|---|---|
| `PI_DEPLOY_PIHOLE_CHECK` | `on`, `report`, `off` (`report`/`off` also follow `PI_DEPLOY_HEALTH`) | `on` |
| `PI_DEPLOY_PIHOLE_WAIT` | Seconds DNS may take to settle | `60` |
| `PI_DEPLOY_PIHOLE_SPEED` | `on`, `off` (off too when the Pi-hole check is off) | `on` |

Run it by hand: `python3 scripts/pihole_check.py check --lan "$(hostname -I | awk '{print $1}')"`.

### Pi-hole lookup speed

Then `pihole_check.py speed` times lookups through 127.0.0.1: a cached one (median of 10) and a new
one, a made-up name that has to go to the upstream (median of 5), plus a new one asked straight from
the Pi to the first upstream. The numbers go in the deploy summary, so a change like dropping a
blocklist or an upstream has a before and after.

- The usual speed is the median of the last 10 deploys (`~/.local/state/pi-deploy-pihole-speed.json`),
  after 3 of them.
- Slow: over twice the usual and over it by 10 ms (cached) or 75 ms (new), and still slow when timed
  again 20 seconds later. Then a Telegram alert, at most once every 6 hours, that says whether the
  upstream is slow from the Pi too (the internet) or only through Pi-hole; ✅ once it's back.
- Never rolls back and never blocks a deploy.

Run it by hand: `python3 scripts/pihole_check.py speed --history /tmp/speed.json`.

Health state is kept under `~/.local/state/`:

```text
pi-deploy-applied       last commit whose apply steps completed
pi-deploy-good          last commit accepted by the health check
pi-deploy-rejected      commit the health check rolled back, or whose bot code didn't compile
pi-deploy-before-*.json snapshot for an interrupted retry
pi-deploy-compose-error.log  full output of the last failed docker compose up
pi-deploy-rollback-logs-*.json  last 40 log lines of the rolled-back containers (private, not sent)
pi-deploy-rollback-claude       issue numbers that already started a cloud Claude (never asked twice)
```

A health rollback is to the **previous commit**, not to an arbitrary container image. `main`
must move to a newer commit before the rejected commit is considered again. This prevents a
broken merge from being retried every 5 minutes.

Pi-hole uses a separate swap test. A failed Pi-hole image or configuration stays out of the live
DNS stack; the previous definition remains running.

## Update container images

The code deployment and container image deployment are intentionally separate:

- `pi-deploy.sh` applies repository and Compose changes after a merge.
- `safe-update.sh` pulls and updates container images one service at a time.
  The weekly maintenance runs it; nothing updates images at night.

Preview an image update:

```bash
bash scripts/safe-update.sh --dry-run
```

Run it in safe order:

```bash
bash scripts/safe-update.sh
bash scripts/safe-update.sh --status
```

Limit or exclude services when diagnosing a change:

```bash
bash scripts/safe-update.sh --only "sonarr radarr"
bash scripts/safe-update.sh --exclude "kometa jellyfin"
```

The script updates least-critical services first and verifies each container before continuing.
If a service breaks, it restores the previously running image and stops the run. If an automatic
or manual update needs to be undone:

```bash
bash scripts/safe-update.sh --status
bash scripts/safe-update.sh --rollback <service>
```

Rollback state is in `/opt/logs/safe-update/` when writable, with a per-user
`~/.local/state/safe-update/` fallback.

## Bot and repository rollback

Do not confuse container rollback with bot rollback:

- `/fix -> Update` backs up the bot's running files and checks Python syntax before replacing
  them.
- `/fix -> Rollback` goes back one update: to the commit before the latest update, whether a merge's
  deploy or `/fix -> Update` made it. It then holds automatic deploys until the next merge. Outside a
  git checkout it restores that bot backup.
- `/fix -> Retry the deploy` (shown only when main's newest commit isn't fully applied) runs
  `pi-deploy.sh` again, health check included, instead of waiting for a newer merge.
- `pi-deploy.sh` rolls the whole checkout and compose stack back after a failed health check.
- `safe-update.sh --rollback <service>` restores the image state for one container.

For an unfinished manual bot update on the Pi, inspect the bot and deploy logs first:

```bash
systemctl status gsbot --no-pager
journalctl -u gsbot -n 100 --no-pager
git status --short --branch
git log -5 --oneline --decorate
```

Never use a hard reset to discard changes unless an operator has deliberately chosen that
recovery. The repository deployment is fast-forward-only and refuses tracked local edits so that
it never destroys a Pi's in-repository work.

## Receiver setup and removal

Install or reinstall the receiver:

```bash
cd ~/homelab-as-code
sudo bash scripts/install-auto-update.sh
```

Remove it and the retired polling timer:

```bash
sudo bash scripts/install-auto-update.sh --remove
```

The installer creates `/etc/gsbot-webhook.env`, configures the systemd unit, and grants only
`sudo systemctl restart gsbot` to the repository owner. Never copy the webhook secret into the
repository or print it in an issue.

On a machine without the `agent` role (the media PC) it sets up only the 5-minute check: no webhook, no secret.

## Root steps setup

Once, after the merge that adds them:

```bash
cd ~/homelab-as-code
sudo bash scripts/install-pi-steps.sh
```

`--status` shows whether it is installed, `--remove` takes it away. Until it is installed the bot's
root-step cards say so. See `scripts/steps/README.md` for how it checks each request.

## Recovery checklist

1. Confirm the receiver is running: `systemctl status pi-github-webhook`.
2. Confirm GitHub and the Pi disagree: compare `git ls-remote` with `git rev-parse HEAD`.
3. Confirm local tracked files are clean: `git status --short --untracked-files=no`.
4. Read the deploy, bot, and container logs.
5. Re-run `pi-deploy.sh` only after the underlying problem is understood.
6. Use `safe-update.sh --rollback <service>` for a bad container image.
7. Use the bot or previous commit rollback for a bad bot/repository change.
8. Push a fixed commit to `main`; do not leave `main` unchanged while repeatedly retrying a reject.
