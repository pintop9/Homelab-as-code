# Hermes: the IT agent for this Pi

Hermes is an IT/DevOps agent that runs on the LAN PC (Omarchy, 192.168.1.2). It runs on
[kagent](https://kagent.dev) 1.0 in minikube, with the `qwen3.5:9b` model in Ollama — the same model
as the Coder agent, which opens pull requests for the bot; `/hermes status` switches. It reaches the
Pi over SSH through a small MCP tool server. The Telegram bot talks to it with `/hermes`; see
`scripts/gsbot/hermes.py` and section 13 of `scripts/gsbot/README.md`.

Read-only checks run without asking. Anything that changes the Pi waits for the owner's Allow/Deny tap:
`ssh_confirm`, `restart_container`, `remove_media` and `restore_media`. `ssh_run` runs a command its gate
proves read-only at once, holds anything else for `ssh_confirm`, and never runs a few (reboot, mkfs, dd,
fsck, reading `.env` / `config.yml` / keys / logins / app data). Every request that leaves the home network
waits for a tap too (`web_confirm`, `browser_navigate`, `http_send`). See "What Hermes can't do on his own".

**Source of truth:** this folder. The live cluster is built only from these files, using the
commands below. The SSH key and the kagent install are the only things that are not in git. After
changing a file here, re-apply it (see "Updating").

Each section below is a short summary. Click **▸ Details** to expand it.

## Files

What every file in `hermes/` is: installer config, the kagent manifests, the SSH tool server and its checks, evals and systemd units.

<details>
<summary><b>Details</b></summary>

| File | What it is |
|---|---|
| `kagent/kagent-config.yaml`, `kagent/kagent-values.yaml` | kagent CLI install config: Ollama as default provider, gRPC reflection on. |
| `manifests/00-ollama-bridge.yaml` | Namespace `ollama` + an ExternalName Service: `ollama.ollama.svc:11434` is `host.minikube.internal:11434`, Ollama on the minikube host (`192.168.49.1`). All in git, so Argo CD keeps it. |
| `manifests/01-modelconfig.yaml` | kagent ModelConfigs. `hermes3-ollama` (old name, kept) and `coder-ollama`: both agents run `qwen3.5:9b` with the same settings — `num_ctx` 24576, temperature 0.6, top_p 0.95, top_k 20 (Qwen's settings for thinking mode; see "Context window"). One shared model, so switching agents in `/hermes status` doesn't reload Ollama. |
| `manifests/02-ssh-mcp.yaml` | Namespace `hermes-tools`: host inventory ConfigMap (`pi`, and `media` once the media PC runs the media: README → "Media on a second machine", step 7), the `hermes-ssh` MCP server Deployment/Service, and the kagent RemoteMCPServer. It mounts the Secret `hermes-ssh-key` (not in git). Also `think-switch` (ConfigMap with a copy of `think-switch/think_switch.py`, Deployment, Service `think-switch.hermes-tools:11434`): Hermes's way to Ollama, see "Keep the load small". |
| `think-switch/think_switch.py` | A small proxy in front of Ollama for Hermes's ModelConfig: a user message whose last line is `/no_think` (the bot's quick-ask mark) goes to Ollama with `"think": false` and Qwen's non-thinking sampling; the marks are removed before the model sees them; an answer that comes back with no text and no tool call (all of it in the thinking, which kagent drops) is asked once more with thinking off (`RESCUE_EMPTY=off` turns that off); everything else passes through. Its log (`kubectl -n hermes-tools logs deploy/think-switch`) has one line per model call: answer and thinking sizes, tool calls, token counts, rescues, never text. Standard library only; runs from the ConfigMap on the tool server's image. After editing it: `python3 hermes/think-switch/embed.py`. Tests: `hermes/ci/tests/test_think_switch.py`. |
| `manifests/03-harness.yaml` | kagent Harness (golang-adk image, Agent Substrate worker pool). |
| `manifests/04-agenttemplate.yaml` | **The agents' instructions and tool bindings.** Hermes: ConfigMap `hermes-prompt` (system prompt with a topic index; the playbooks themselves are in `ssh-mcp/playbooks/`) + AgentTemplate `hermes-it`. The Coder: ConfigMap `coder-prompt` + AgentTemplate `coder-it`. `hermes/ci/check-templates.py` (CI) checks that every prompt and reference exists, that every bound tool server and `hermes-ssh` tool really exists (a misspelt tool would otherwise just be missing at runtime), and that tools which change something or reach outside (`web_confirm`, `ssh_confirm`, `browser_navigate`, every browser tool that isn't on a short list) are only bound with approval, in every `*agenttemplate*.yaml`. |
| `manifests/04a-agenttemplate-k8s-only.yaml` | Old first version that manages the cluster only. Not applied; kept for reference. |
| `manifests/05-agent.yaml` | The Agents `hermes` (ops) and `coder` (bot code): template + harness. The bot's `/hermes status` picks which one gets your messages; automatic alerts always go to `hermes`. |
| `manifests/06-playwright-mcp.yaml` | Headless browser MCP server (Playwright MCP, pinned image) in `hermes-tools` + RemoteMCPServer `playwright`. Isolated profile, no screenshots to the model, `--snapshot-mode none`. |
| `manifests/07-github-mcp.yaml` | GitHub's hosted MCP server as RemoteMCPServer `github`: read-only, toolsets repos/issues/pull_requests/actions. The token comes from Secret `github-mcp` in `kagent` (not in git). |
| `ssh-mcp/server.py` | The MCP tool server: `list_hosts`, `pi_checkup` (the whole Pi in one call, PROBLEM / WARNING / OK verdicts), `system_check` (hardware and power, processes, OOM kills, boots, clock, timers, security, containers, web UI endpoints), `container_check` (one container in depth: state, CPU samples against its limit, the busiest processes and threads, CPU throttling, the gluetun network it depends on, recent logs grouped by repeated error, and a RESTART verdict: won't help / stopgap only / may help / not needed, so Hermes explains the cause instead of restarting), `log_search` (a phrase in the journal and container logs), `ssh_diagnose` (Hermes's one named-check tool: the plain checks, the `system_check` and `storage_diagnose` checks and a `/var/log` file as `check="log_file"`; Hermes and the Coder are bound to it instead of those three, which stay on the server), `security_audit` (SSH logins and failed logins, open ports, sshd settings, users, security updates), and the new `ssh_diagnose` checks for time sync, OOM kills, timers, container health, reboots and the boot disk, `storage_diagnose`, `library`, `ssh_read_log`, `web_read` (text-only page fetch, capped, internal IPs blocked), `http_request` (curl for URLs and APIs: GET / HEAD / OPTIONS, headers, timeout; status, timing, key headers and a capped, redacted body); both answer at once for home addresses and hold anything outside for `web_confirm`, `recent_commits` (last N commits of main, from the Pi's checkout), `media_apps` (Sonarr/Radarr/qBittorrent APIs; API keys are read and used on the Pi only), `network_check` (VPN leak check, internet, DNS/Pi-hole, Cloudflare tunnel, ping, port, TLS certificate: trusted, right name, days to expiry; `ssh-mcp/pi_scripts/cert_check.py`; an outside target is held for `web_confirm`), `stack_info` (compose layout without env values, image ages, container updates, apt, auto-deploy), `remember`/`recall` (long-term notes in `~/.hermes/notes.jsonl` on the Pi; `recall` ranks them by meaning with `nomic-embed-text` in Ollama, so "downloads stuck" finds a note about gluetun losing the VPN, and falls back to matching words when the PC's Ollama doesn't answer. Env: `EMBED_MODEL` (empty = words only), `OLLAMA_URL`, `RECALL_MIN_SCORE`), `hermes_help` (fixed help text: abilities and approvals), `playbook` (the detailed steps for one topic, such as storage or network, read from `ssh-mcp/playbooks/<topic>.md` when Hermes needs them), `ssh_run` (any command: read-only ones run at once and their output is redacted, changes are held with a request id for the approval-gated `ssh_confirm`, a few are always refused; pending requests live in the pod's memory for 15 min, so `hermes-ssh` stays at 1 replica; cases in `ssh-mcp/tests/test_gate.py` and `test_secret_reads.py`), and the approval-gated `ssh_confirm`, `web_confirm` (sends one held outside request), `restart_container`, `remove_media`, `restore_media`, `forget`, `http_send` (POST / PUT / PATCH / DELETE). For the Coder: `code_files`, `code_search`, `code_read`, `stage_edit`, `show_change`, `discard_change` and the approval-gated `open_pr` (see "The Coder"). The scripts the new checks run on the Pi are plain files in `ssh-mcp/pi_scripts/` (test one with `ssh pi@<pi> python3 - <check> < ssh-mcp/pi_scripts/system_check.py`). Baked into the `hermes-ssh-mcp` image (`ssh-mcp/Dockerfile`), built by `.github/workflows/hermes-image.yml`. |
| `ssh-mcp/playbooks/` | **Hermes's per-topic playbooks** (containers, system, logs, storage, ssh, downloads, network, stack, memory, library, github, web, issues, improve): which check answers which question and how to read it. Hermes opens one with `playbook(topic)` the first time a chat touches that topic, so they stay out of the fixed prompt. The prompt keeps a one-line index of them; `ssh-mcp/tests/test_playbook.py` checks that the index, the files and the tool bindings agree. Edit a playbook here; it ships with the tool server image. |
| `ssh-mcp/requirements.txt` | Its Python deps (pinned; installed into the image by `ssh-mcp/Dockerfile`). |
| `ssh-mcp/known_hosts` | The Pi's SSH host key (public), so the tool server verifies the host. The media PC's key is its `host_key` in `02-ssh-mcp.yaml`. |
| `ollama/hermes3-it.Modelfile` | Rollback only. `hermes3-it` = `hermes3:8b` with a fixed chat template (its stock template drops the system prompt when tools are sent). qwen3.5:9b's stock template doesn't either, so it needs no Modelfile. |
| `evals/run_evals.py`, `evals/questions.json` | Fixed questions that score Hermes (right tools, tone, length). Approval requests are always denied, so a run never changes the Pi. See "Measure it". |
| `ci/install-ci-runner.sh` | Runners on the PC for the everyday GitHub checks (label `pc-ci`). See "Checks on the PC instead of GitHub's minutes". |
| `build-on-pc.sh` | Run on the Pi when `hermes-image` fails on `main` (GitHub refuses jobs): builds the tool image on the PC, tests it inside, loads it into the PC's minikube. Not live until a PR pins it. See "Updating". |
| `ensure-image.sh` | Run by both installers: if the pinned tool image is neither in this minikube nor on Docker Hub, builds it here from the commit in its tag, tests it and loads it. |
| `ci/hermes-health.py`, `ci/install-pc-runner.sh` | Hermes's health check after each deploy and every hour, run by `.github/workflows/hermes-health.yml` on a runner on the PC; fixes a broken model link itself (`ci/hermes-heal.sh`), Telegram when it's still down. See "Health check after each deploy". Tests: `python3 -m unittest discover -s hermes/ci/tests`. |
| `systemd/minikube.service` | User unit: starts minikube at boot (waits for Docker). |
| `systemd/hermes-a2a.service` + `hermes-a2a.service.d/after-minikube.conf` | User unit: exposes kagent's A2A API on `192.168.1.2:8083` for the Pi's bot. Starts after minikube and restarts if it drops. |
| `systemd/hermes-ui.service` | Optional user unit: kagent UI on `http://localhost:8082`. |
| `systemd/hermes-status.service` + `status/hermes-status.py` | User unit: read-only cluster status on `192.168.1.2:8084` for the bot's `/hermes status` (minikube node, agents' Ready, pods in kagent / hermes-tools / argocd, Argo CD sync and health). Only names and states, cached 15 s; the firewall lets only the Pi in. Tests: `python -m unittest discover -s hermes/status/tests`. |

</details>

## Two agents: Hermes and the Coder

Hermes (`qwen3.5:9b`) runs the Pi's IT; the Coder (the same model) makes small fixes to the bot as pull requests. `/hermes status` picks which one you talk to.

<details>
<summary><b>Details</b></summary>

- **Hermes** (`hermes`, `qwen3.5:9b`): ops. Checks and fixes the Pi; gets every automatic alert.
- **The Coder** (`coder`, `qwen3.5:9b`): small fixes to the Telegram bot's code (`scripts/gsbot/`),
  delivered as pull requests that the owner approves and merges.

`/hermes status` in Telegram shows both (with what Ollama has loaded and how much of it is on the
GPU) and a button per agent. The choice is kept in `scripts/gsbot/hermes_agent_state.json` on the
Pi; a switch starts a new conversation. Approval buttons, questions and replies to older messages
keep going to the agent that sent them.

Model measurements on the RTX 4060 laptop (8 GB), with Hermes's prompt and sampling, 6 typical
requests × 3 rounds (tool choice only, the tools weren't run):

| | `qwen3:8b` | `qwen3.5:9b` |
|---|---|---|
| right tool on the first try | 12/18 (always missed "is the Pi OK?" and "restart sonarr") | 18/18 |
| in memory at 16k context | 6.3 GB, 100% GPU | 6.5 GB, 85% GPU |
| generation speed | 34–36 tokens/s | 28–30 tokens/s |
| time per request | 2.7–21.8 s | 2.2–42.5 s (the 42.5 s one included a 26 s first read of the prompt) |
| loading the model | 5.7–9.4 s | 9.1–12.4 s |

2026-12-19: Hermes moved from `qwen3:8b` to `qwen3.5:9b` at 24k context (its table numbers at 24k: 6.7 GB, 84% on GPU), the Coder's model and settings, so the two agents share one loaded model. qwen3.5 has no `/think`/`/no_think` soft switch: thinking is set per API call (Ollama's `think` field), which kagent never sends, so Ollama thinks on every ask. Since 2026-12-22 Hermes reaches Ollama through `think-switch` (`think-switch/think_switch.py`), which turns the bot's `/no_think` mark on a quick ask into `"think": false`; see "Keep the load small".

Pull the models on each OS before using an agent there (the installers do it).

### Context window

Each agent's conversation has to fit in its model's `num_ctx`. On 2026-12-01 two Coder replies came
back empty: each used 16,384 tokens in total (16,330 and 16,344 of input, 40 and 54 of output), the
whole 16k window, after a long conversation full of `code_read` output. The Coder now has 24k.
Measured with `qwen3.5:9b`, the window ~85% full of real bot code:

| `num_ctx` | memory | on GPU | prompt reading | writing |
|---|---|---|---|---|
| 16384 | 6.5 GB | 85% | 1,516 tok/s | 28.5 tok/s |
| 24576 | 6.7 GB | 84% | 1,462 tok/s | 25.6 tok/s |
| 32768 | 6.9 GB | 81% | 1,382 tok/s | 20.5 tok/s |

Hermes runs the same 24k since 2026-12-19 (at 16k `qwen3:8b` took 6.3 GB and ran 100% on the GPU;
`qwen3.5:9b` at 24k takes 6.7 GB, 84% on the GPU — part of the model on the CPU, comfortable with
32 GB RAM, writing ~26 tok/s by the table above). The extra room also means the two agents share
one loaded model. If Hermes feels slower than the room is worth, set his `num_ctx` back to
"16384" in `01-modelconfig.yaml`.

**Automatic handover.** The bot reads each reply's size from kagent's `kagent.dev/a2a/usage`
metadata and the limit from `num_ctx` in `01-modelconfig.yaml`. When your chat's conversation passes
85% (`HERMES_HANDOVER_AT`, 0 = off), the bot asks Hermes, in that conversation, for a short handover
note (what you asked, what he found and changed, what's open), starts a fresh conversation, and puts
the note in front of your next message there. Telegram shows "🔄 conversation N% full, continuing in a
fresh one"; you just keep talking. If a single reply fills the whole window first, the answer is cut
("This conversation is full …"), and the next message starts fresh without a note.

`ask_user` takes `questions` as a list of objects (`[{"question": "...", "choices": [...]}]`, kagent
`go/adk/pkg/tools/ask_user.go`). In the same long conversation the Coder sent it plain text 5 times;
kagent rejected each call, so no question reached Telegram. Both prompts now show the format with an
example. In fresh one-question tests `qwen3.5:9b` used the right format with the old prompt too, so
whether the example prevents the failure in long conversations is not measured.

</details>

## The Coder

The Coder reads only the bot's code, stages one find/replace at a time, and opens a PR only after your Allow. The tool server enforces the limits, not the model.

<details>
<summary><b>Details</b></summary>

The Coder's instructions are in `coder-prompt` (`04-agenttemplate.yaml`). Its tools are in the tool
server (`ssh-mcp/server.py`), and the server enforces the limits, not the model:

- `code_files`, `code_search`, `code_read`: read the bot's code on GitHub's main (the repo is
  private, so this needs the `github-mcp` token). Only `scripts/gsbot/` `.py`/`.md`/`.sh`; never `.env`.
- `stage_edit(path, find, replace)`: one exact find/replace, kept on the server. `find` must match
  exactly once; Python that doesn't compile is refused. At most 3 files and 12 edits per change.
  An edit whose `replace` equals its `find` is refused (it changes nothing).
- One change is staged at a time, and the server can't tell chats apart (kagent opens an MCP session
  per tool call). So when the staged change has had no edit for 10 minutes (`CODE_IDLE`), the next
  `stage_edit` is refused once with what is staged (id, files, age); calling again adds to it. The
  prompt has the Coder ask the owner first. Seen on 2026-12-17: a new chat added its edit to the last chat's change.
- `show_change`, `discard_change`: the staged diff with its `change_id`, when it was last edited, whether
  each Python file compiles and which pyflakes warnings the change fixed or added (`pyflakes` in
  `requirements.txt`); or throw it away. The prompt has the Coder always report from `show_change`, open a
  PR only when the owner asked for one, and reply with the diff even when `open_pr` is denied (on 2026-12-17
  it went straight to `open_pr` when asked for the diff first, and its reply after the Deny was empty).
- `open_pr(change_id, title, summary)`, **needs the owner's Allow tap**: creates `coder/<title>-<id>` from the
  commit it read, commits the files there and opens a pull request `[coder] <title>`. It never
  writes to main. CI runs the bot's tests on the PR (also on the Pi); the owner merges.

The token: `open_pr` uses the same token as the GitHub MCP (Secret `github-mcp`, copied into
`hermes-tools`). It needs **Contents: Read and write** and **Pull requests: Read and write** on
your-github-user/homelab-as-code; without them `open_pr` answers with that message and keeps the change staged.
GitHub doesn't offer branch protection or rulesets for this private repo on the free plan (its API
answered 403), so main isn't protected on GitHub's side: the limit to `coder/*` branches is in
`server.py`. The GitHub MCP server stays read-only (`X-MCP-Readonly: true` in `07-github-mcp.yaml`).

Test it without GitHub: `CODE_SOURCE_DIR=<checkout> python server.py` reads the code from a local
checkout; `open_pr` refuses in that mode. `cd hermes/ssh-mcp && python -m unittest discover -s tests`.

Live trial (Windows PC, 2026-12-01, trial server in this mode, a temporary agent with the Coder's prompt
and `qwen3.5:9b`). Task: change the reply to `/hermes answer` when there's no open question.
- First run: it used kagent's built-in sandbox tools (`read_file`, `bash`, `write_file`), found an
  empty sandbox, wrote an invented `hermes.py` there and tried to stage an edit from it; the server
  refused ("find was not found"). kagent has no per-agent switch for those tools (only global Helm
  `builtinTools` settings, which would also change Hermes; bash is now off for all agents, see
  "No bash in the sandbox"), so the prompt now starts with
  "THE MOST IMPORTANT RULE": never use them.
- Second run (new prompt), 51 s: one `read_file` call (failed), then `code_search` and `code_files`,
  found the line (`hermes.py:1276`), read around it with `code_read`, staged one correct edit
  (compiles), showed it with `show_change` and reported it without opening a PR, as asked.
  Three `code_read` calls had `start="1270, lines=50"`; the server now reads both numbers from that.
- `open_pr` was not run live (no write token yet); it is covered by unit tests with a mocked GitHub.

</details>

## Roll back to the previous model

Point `hermes3-ollama` back at `qwen3:8b` (the installers still pull it), or all the way to `hermes3-it`.

<details>
<summary><b>Details</b></summary>

The installers provision `qwen3:8b` and `qwen3.5:9b`, so the first rollback needs no download: set
`model: qwen3:8b` and `num_ctx: "16384"` in `01-modelconfig.yaml` and apply it
(`kubectl apply -f hermes/manifests/01-modelconfig.yaml`); the bot's `/no_think` switching comes
back by itself, since its gate keys off the model name. For the `hermes3-it` rollback the
installers do not download the model: pull and create it on the PC running Ollama:

```bash
ollama pull hermes3:8b
ollama create hermes3-it -f hermes/ollama/hermes3-it.Modelfile
```

Then edit `hermes/manifests/01-modelconfig.yaml` to use `hermes3-it`, set temperature to `"0.2"`,
remove the Qwen `top_p` and `top_k` settings, and apply the ModelConfig:

```bash
kubectl apply -f hermes/manifests/01-modelconfig.yaml
```

</details>

## Set it up (scripted)

Linux (Pop!_OS/Ubuntu with apt, Arch/Omarchy with pacman): `bash hermes/install.sh --install-tools --firewall`. Windows: `hermes\wsl\install.ps1` in an Administrator PowerShell. Safe to re-run.

<details>
<summary><b>Details</b></summary>

All the steps below, automated and safe to re-run (they skip what's done):

| PC | Command (from the repo folder) |
|---|---|
| Linux | `bash hermes/install.sh --install-tools --firewall` |
| Windows (WSL 2) | `powershell -ExecutionPolicy Bypass -File hermes\wsl\install.ps1` (Administrator PowerShell), see "Windows (WSL)" below |
| Terraform for the cluster part (Linux) | first `hermes/install.sh --no-cluster` (tools, model, SSH key, minikube, start at boot), then `cd hermes/terraform && terraform init && terraform apply` |

- **Linux (`install.sh`):** installs the tools (with `--install-tools`, checksums verified; apt on Pop!_OS/Ubuntu, pacman on Arch/Omarchy, where Ollama is `ollama-cuda` with an NVIDIA GPU; you're added to the `docker` group: log out and in, then run it again), builds the model, starts minikube, installs kagent, points cluster DNS at the Pi-hole, creates the SSH key and copies it to the Pi, asks once for the GitHub token (Enter skips), sets up Hermes's memory on the Pi (`SHARED_MEMORY=no` skips it), gets the tool server's image (built here if no one has it, see `ensure-image.sh`), applies the manifests, sets up Argo CD, waits for the agent to be Ready, and sets up start-at-boot. It finds the PC's LAN address itself (`LAN_IP` to override).
- **Windows (`wsl/install.ps1` + `wsl/setup.sh`):** the same steps inside WSL 2 with Docker Engine (no Docker Desktop), Ollama on Windows for the GPU, and Argo CD. Details in "Windows (WSL)" below.
- **Linux start-at-boot:** systemd user units.
- **Windows start-at-boot:** the Task Scheduler task "Hermes WSL" (`wsl/keep-wsl-running.ps1`) keeps WSL running from Windows startup and starts it again within 5 minutes if it stops; systemd inside WSL starts minikube and the port-forwards. On a laptop, turn sleep off when plugged in.
- **Terraform (`hermes/terraform/`):** kagent from its Helm chart, the namespaces, the SSH key Secret, manifests 00–05 (the tool server runs the image tag pinned in `02-ssh-mcp.yaml`), and a restart of the tool server when `known_hosts` changes. It's for a fresh cluster. Its state contains the SSH key, so `*.tfstate` and `terraform.tfvars` are git-ignored. The default `ollama_host` (`host.minikube.internal`) also fits WSL, where `setup.sh` relays that address to Ollama on Windows.

The `ai-agent` role of `./install.sh` (repo root) calls `hermes/install.sh`.

</details>

## Rebuild from scratch on a new PC (by hand)

Every step the installers do, by hand: CLIs, model, minikube + kagent, the Pi's SSH key, the manifests in order, and the systemd units.

<details>
<summary><b>Details</b></summary>

Prereqs: Docker, with your user in the `docker` group; Ollama listening on `0.0.0.0:11434`; and
`~/.local/bin` on PATH. Nothing below needs sudo except the firewall.

```bash
# 1. CLIs (into ~/.local/bin), minikube v1.39+, kubectl, helm v3, kagent CLI v1.0.0
#    (download the release binaries and check their .sha256 files; the get-kagent script wants sudo)

# 2. Model
# Set OLLAMA_FLASH_ATTENTION=1 and OLLAMA_KV_CACHE_TYPE=q8_0 for Ollama first: 16k context then fits in 8 GB VRAM
# OLLAMA_KEEP_ALIVE=24h keeps the model loaded between chats (Ollama's default unloads it after 5 min)
ollama pull qwen3:8b
ollama pull qwen3.5:9b          # the Coder's model (Agent coder)
ollama pull nomic-embed-text    # recall's meaning search (~0.3 GB; without it recall matches words only)

# 3. Cluster + kagent
minikube start --driver=docker --kubernetes-version=v1.37.0 --cpus=8 --memory=12g --disk-size=40g
cd hermes/kagent
OLLAMA_API_KEY=ollama kagent --config kagent-config.yaml install --namespace kagent   # key is a placeholder; local Ollama ignores it
kubectl rollout status deployment/kagent-controller -n kagent --timeout=600s
cd ../..
# Cluster DNS → the Pi-hole (router as fallback): the "cluster DNS" block of hermes/install.sh

# 4. SSH key for the Pi (never commit the private key)
ssh-keygen -t ed25519 -N '' -C hermes-agent@omarchy -f ~/.ssh/hermes_pi_ed25519
ssh-copy-id -i ~/.ssh/hermes_pi_ed25519.pub pi@192.168.1.3        # asks for the Pi password once
ssh-keyscan -t ed25519 192.168.1.3 > hermes/ssh-mcp/known_hosts      # check it matches the Pi's key
kubectl create namespace hermes-tools
kubectl -n hermes-tools create secret generic hermes-ssh-key \
  --from-file=id_ed25519=$HOME/.ssh/hermes_pi_ed25519 --from-file=known_hosts=hermes/ssh-mcp/known_hosts

# 5. Apply in order (00 finds Ollama by name: host.minikube.internal)
for f in 00-ollama-bridge 01-modelconfig 02-ssh-mcp 03-harness 06-playwright-mcp 07-github-mcp 04-agenttemplate 05-agent; do
  kubectl apply -f hermes/manifests/$f.yaml
done
kubectl -n hermes-tools rollout status deploy/hermes-ssh --timeout=240s
kagent agent get hermes        # READY True

# 5b. GitHub MCP (optional). Fine-grained PAT, only repo your-github-user/homelab-as-code:
#     Contents read, Issues read/write, Pull requests read, Actions read.
read -rsp 'GitHub token: ' T && kubectl -n kagent create secret generic github-mcp --from-literal=authorization="Bearer $T"; unset T
kubectl apply -f hermes/manifests/07-github-mcp.yaml
kubectl get remotemcpserver github -n kagent    # ACCEPTED True, tools discovered
# then bind the GitHub tools in 04-agenttemplate.yaml (see the github block there) and re-apply it

# 5c. Argo CD follows main (read-only deploy key; reuse ~/.ssh/argocd_homelab-as-code_ed25519 if it exists)
kubectl create namespace argocd
kubectl apply -n argocd --server-side -f https://raw.githubusercontent.com/argoproj/argo-cd/v3.6.3/manifests/install.yaml
ssh-keygen -q -t ed25519 -N '' -C "argocd-hermes@$(hostname) (read-only deploy key)" -f ~/.ssh/argocd_homelab-as-code_ed25519
cat ~/.ssh/argocd_homelab-as-code_ed25519.pub   # add it on GitHub: homelab-as-code → Settings → Deploy keys, write access OFF
kubectl -n argocd create secret generic repo-homelab-as-code --from-literal=type=git \
  --from-literal=url=git@github.com:your-github-user/homelab-as-code.git --from-file=sshPrivateKey=$HOME/.ssh/argocd_homelab-as-code_ed25519 \
  --dry-run=client -o yaml | kubectl label --local -f - argocd.argoproj.io/secret-type=repository -o yaml | kubectl apply -f -
kubectl apply -f hermes/argocd/hermes-app.yaml

# 6. Start at boot (user units, no sudo)
mkdir -p ~/.config/systemd/user/hermes-a2a.service.d
cp hermes/systemd/*.service ~/.config/systemd/user/
cp hermes/systemd/hermes-a2a.service.d/after-minikube.conf ~/.config/systemd/user/hermes-a2a.service.d/
install -m 755 hermes/status/hermes-status.py ~/.local/bin/hermes-status.py
systemctl --user daemon-reload
systemctl --user enable --now minikube hermes-a2a hermes-ui hermes-status
loginctl enable-linger $USER
```

Firewall on the PC (ufw): allow `11434/tcp` from `192.168.1.3` and `192.168.49.0/24`, and `8083/tcp` + `8084/tcp`
from `192.168.1.3`. Deny those ports from anywhere else.

On the Pi: set `HERMES_URL=http://192.168.1.2:8083` in `scripts/gsbot/.env`.

</details>

## Updating

Tool server code: merge to `main` and Argo CD rolls out the new image. If `hermes-image` fails on `main` with "image was NOT built" (GitHub refuses jobs for billing), run `bash hermes/build-on-pc.sh` on the Pi, then merge the image lines it prints. Instructions and tool bindings: `kubectl apply` the changed manifest.

The repo folder itself (on Omarchy and in WSL) follows `main` by itself once you run `bash pc/install-auto-update.sh` there: see [pc/README.md](../pc/README.md#keep-the-repos-up-to-date-omarchy-wsl-and-windows).

<details>
<summary><b>Details</b></summary>

```bash
# tool server code: merge the change to main. hermes-image.yml builds the image and pins its
# sha-<short> tag in 02-ssh-mcp.yaml; Argo CD rolls it out (no Argo: kubectl apply -f that file)
# hermes-image failed with "image was NOT built"? Hermes still runs the old image. On the Pi, no sudo:
bash hermes/build-on-pc.sh             # or with the commit the error names; HERMES_PC_SSH = the PC's SSH name (default omarchy)
# it builds on the PC, runs the tests inside the image and loads it into the PC's minikube. Not live yet:
# merge a PR with the two image lines it prints. The image is only in that minikube, not on Docker Hub: on the
# PC's other OS, run `bash hermes/ensure-image.sh` (the installers do), which builds it there too.
# Once GitHub's runners are back, hermes-image runs again, pushes and pins its own build

# instructions / tool bindings (wait ~1 min after a tool change so kagent sees the new tool first)
kubectl apply --dry-run=server -f hermes/manifests/04-agenttemplate.yaml && kubectl apply -f hermes/manifests/04-agenttemplate.yaml
kagent agent get hermes
```

</details>

## Windows (WSL) and shared memory

Both OSes of the PC run the same Hermes: config from git through Argo CD, memory in `kagent-db` on the Pi.

<details>
<summary><b>Details</b></summary>

The PC dual-boots. Both OSes run the same Hermes:

- **Config:** from git. Argo CD on each OS syncs `hermes/manifests` from main.
- **Memory:** chats, tasks, sessions and long-term memory are in one Postgres + pgvector on the
  Pi (`kagent-db` in the root `docker-compose.yml`, root README → "Hermes memory on the Pi").
- **Address:** Windows relays its LAN address `:8083` to Hermes in WSL, so the A2A port is on the
  same LAN address as on Omarchy. The bot's `HERMES_URL` stays the same.

**Memory on the Pi, once per OS** (`install.sh` and `wsl/setup.sh` run it as step 5b):

```bash
bash hermes/kagent/use-shared-db.sh          # --undo: back to this OS's own database
# "pending-install"? The kagent CLI's install timed out in helm while kagent came up fine:
bash hermes/kagent/use-shared-db.sh --fix-pending
```

Each OS's own earlier chats are never copied to the Pi: kagent numbers task events per database,
so both OSes start at 1 and a copy or merge would drop or replace one side's events.

**Windows' older chats** (from before its switch) stay in WSL's bundled database. To see them, in WSL:

```bash
bash hermes/kagent/use-shared-db.sh --undo   # Hermes shows Windows' own old chats (new chats go there too)
bash hermes/kagent/use-shared-db.sh          # back to the shared memory on the Pi
# or read them without switching:
kubectl -n kagent exec deploy/kagent-postgresql -c postgresql -- psql -U postgres -d kagent -c 'SELECT * FROM kagent.session'
```

How it works (kagent 1.0):
- **On the Pi**, over SSH with Hermes's key, it runs `kagentdb/setup-kagent.sh`:
  - pgvector goes in schema `extensions`, where kagent looks for it;
  - kagent's own `setup.sql` (vendored from kagent v1.0.0) creates the roles `kagent_owner` /
    `kagent_readwrite`, the logins `kagent_owner_user` / `kagent_readwrite_user` and the schema
    `kagent`.

  The logins' passwords are made once into `kagentdb/logins.env` on the Pi (git-ignored, 600).
- **On the PC**, it stores the two connection strings in the Secrets `kagent-pi-db-owner` /
  `kagent-pi-db-readwrite`. Then it runs `helm upgrade kagent --reuse-values -f
  kagent/kagent-values-shared-db.yaml`, which switches to those Secrets, password logins and
  `vectorEnabled: true`, and restarts the controller. The controller runs kagent's migrations
  on the Pi as the owner; at runtime it uses the read/write login only.
- **The bundled database stays,** because Substrate (kagent's sandbox runtime) uses it too.
  This OS's earlier chats stay there; `--undo` shows them again.
- **Long-term memory** is Hermes's own notes (`remember` / `recall` / `forget` in `ssh-mcp/server.py`,
  stored on the Pi), searched by meaning with `nomic-embed-text`. kagent's built-in memory
  (Harness `spec.kagent.memory.modelConfigRef`, table `kagent.memory`, `vector(768)`) stays off on
  purpose: it would add a second set of memory tools and save every 5th message on its own, which
  confuses an 8B model. The table is ready if that changes.

**Windows, one command** (Administrator PowerShell, from the repo folder):

```powershell
powershell -ExecutionPolicy Bypass -File hermes\wsl\install.ps1
```

- `wsl/install.ps1` (Windows side):
  - uses the existing WSL distro (Debian by default; `-Distro Ubuntu-24.04` for another) or
    installs it, turns systemd on, sets NAT networking in `.wslconfig`
    (the old file is kept as `.bak-*`). **Not mirrored:** in mirrored mode WSL puts a seccomp
    listener on PID 1 that every process inherits, so gVisor's systrap platform can't install its
    own (`EBUSY`) and every Hermes sandbox dies with `creating process: out of memory`
    (agent-substrate/substrate#4163). Check with `grep Seccomp_filters /proc/1/status` in WSL: it must be `0`;
  - installs Ollama for Windows (GPU), sets `OLLAMA_HOST=0.0.0.0:11434`, `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0` and `OLLAMA_KEEP_ALIVE=24h`, pulls `qwen3:8b` and `qwen3.5:9b`;
  - adds firewall rules: Ollama from the Pi and WSL/minikube, A2A 8083 only from the Pi, and sets
    the home Wi-Fi to Private if Windows had it as Public (Public blocked the Pi);
  - relays `<LanIp>:8083` to Hermes in WSL (`127.0.0.1:18083`) with `netsh interface portproxy`.
    The LAN can't reach WSL's NAT address, while Windows reaches WSL on localhost. The bot's
    `HERMES_URL` stays `http://192.168.1.2:8083`;
  - registers the Task Scheduler task "Hermes WSL" with `wsl/keep-wsl-running.ps1`: it starts WSL at Windows
    startup and at logon, holds a hidden `wsl.exe` open in it (WSL stops a distro soon after its last `wsl.exe`
    ends, even while systemd services run), and starts it again within 5 minutes if it stops. If WSL won't
    start from a task before sign-in on that PC, the script switches the task to start at logon and says so.
- `wsl/setup_step.py` runs only the WSL half (`setup.sh`) from the bot: `/steps` → 🐧 WSL, with the gaming PC in Windows. It works once
  `install.ps1` has run by hand on that PC: it takes the address and limits from that run, never asks anything, never restarts WSL or
  Windows, and says ✅ only when the Pi gets Hermes's answer on 8083.
- `wsl/setup.sh` (runs inside WSL, the same steps as on Omarchy):
  - Docker Engine (no Docker Desktop), kubectl, minikube, helm and the kagent CLI, with
    checksums checked;
  - minikube, then finds the address where Ollama on Windows answers from inside the cluster;
  - kagent, then (step 5b) its memory moved to the Pi with `kagent/use-shared-db.sh` when kagent-db runs there (`SHARED_MEMORY=no` skips it);
  - the SSH key for the Pi (asks for the Pi's password once) and the GitHub token (asked, never
    echoed);
  - the tool server's image (built here if no one has it), the manifests, Argo CD with its own read-only deploy key (printed at the end: add it on
    GitHub), and the same systemd user units as on Omarchy.
- The relay (`hermes-ollama-relay`, user unit, `wsl/ollama-relay.sh`) forwards to Ollama on Windows. It
  listens on 11435, and the system unit `hermes-ollama-redirect` turns the cluster's `192.168.49.1:11434`
  into 11435. Git's address stays as it is.
  <details><summary>Where it finds Windows</summary>

  It picks Windows's address each time it starts: WSL's default gateway first, then the PC's LAN address.
  The gateway changes on every WSL restart (`wsl --shutdown`, reboot), and a WSL restart restarts the relay,
  so it follows. An older setup wrote the address into the unit once; after a WSL restart it pointed at
  nothing and Hermes stopped answering (curl from minikube to `192.168.49.1:11434` timed out).
  Until Ollama answers, nothing listens and systemd tries again every 15 s.
  `hermes-ollama-relay --check` prints the address it would use; `journalctl --user -u hermes-ollama-relay`
  shows the one it chose.
  </details>
- Switching networking mode (`.wslconfig`, then `wsl --shutdown`)? Re-run `wsl/setup.sh`.
- Docker in WSL gets fixed address pools (`/etc/docker/daemon.json`): with a full-tunnel VPN on Windows,
  dockerd otherwise fails with "all predefined address pools have been fully subnetted".
- Re-running either script is safe.

### "Hermes offline: input was not accepted" after a restart

kagent couldn't start Hermes's sandbox. First check `kubectl -n kagent get agent hermes`: right after a WSL or
minikube restart it isn't Ready for a few minutes while the pods come back, and that clears by itself.
If it stays not Ready, read the sandbox logs. runsc runs in the worker pod, not in atelet, and logs only to its stdout:
`kubectl -n kagent logs deploy/kagent-default --since=1h | grep -iE "runsc|RestoreWorkload|Platform|exit status"`
(also check `kubectl -n ate-system logs ds/atelet --all-containers --since=1h | grep "runsc start"`). `while starting "kagent" application container: while running runsc
start: exit status 128` on `RestoreWorkload` means the snapshot every chat starts from no longer restores on this
machine, usually after a WSL or kernel update. `/new` doesn't help, because new chats use the same snapshot.

Fix: raise `HERMES_SNAPSHOT_GENERATION` in `manifests/03-harness.yaml` by one and merge. Argo CD applies it, and
kagent builds a fresh snapshot (a few minutes; `kubectl -n kagent get agent hermes` shows Ready again). Hermes's
memory is in the database, not the snapshot. The bot resends a not-accepted message for up to a minute
(`HERMES_BUSY_WAIT`) before reporting it.

The logs from before a restart are gone once the pods restart, so save them while it's failing
(`... --previous` gives the last container's logs).

About the gVisor platform: runsc uses its default, systrap (the worker log shows `Platform: systrap`), and it works on
the WSL 2 kernel (checked on 6.18.58.1, WSL 3.0.5, gVisor release-20261102.0). There is no setting to change it:
neither the WorkerPool `kagent-default` nor the SandboxConfig `gvisor-default` has a platform field, and the worker pod
doesn't mount `/dev/kvm`, so kvm wouldn't work without changes to substrate. Only look at ptrace or kvm if the worker log
shows systrap itself failing (`SIGSYS`, `seccomp`, or a systrap error), not for exit status 128 alone.

</details>

## What Hermes can't do on his own

Text on a web page or in a log can try to give Hermes orders. These rules live in the tool server, so they
hold even if he believes such text: he can't read a login file, and nothing leaves the home network without your tap.

<details>
<summary><b>Details</b></summary>

- **Login files are never read, also not with a tap:** `~/.ssh` (except `*.pub`), `~/.codex`, `~/.claude`,
  `~/.claude.json`, `~/.config/gh`, `~/.docker`, `~/.aws`, `~/.kube`, `~/.netrc`, `.git-credentials`, `.git/config`,
  `/etc/gsbot*`, every `.env` file, everything under `/mnt/HDD/appdata`, home-folder backups (`~/*.tgz`,
  `~/*.json`) and the bot's `scripts/gsbot/*.json`. It doesn't matter how the path is written (`~`, `$HOME`,
  relative, `..`, quotes, `/proc/self/root`, wildcards, `<`). Names and sizes in app data (`ls`, `du`) are fine.
- **Reading a whole folder that has a login file in it is refused too:** `grep -r`, `tar`, `cp -r`, `find ... -exec cat`,
  a Docker mount and the like on `~`, `~/.config`, the repo's root, `/mnt/HDD`, `/` and so on. The refusal names the login
  file. `grep -r` on a folder without one (`/var/log`, `~/Drive/docs`) still waits for your tap.
- **Read without a tap:** files under `/var/log` and `/opt/logs`, a few status files in `/proc` and `/sys`, and the
  repo's code, docs and yaml files (not `.git/`, `config/` or files kept only on the Pi). Any other file, and any flag
  the gate doesn't know, waits for `ssh_confirm`. `ps` with processes' environments waits too.
- **Outside requests are held:** `web_read`, `http_request` and `network_check` with an outside target look nothing
  up and send nothing. They give a request id, and `web_confirm(request_id, url)` sends exactly that request (same
  method, URL and headers), once, within 15 minutes. A page that redirects to another site is held again. In
  `ssh_run`, `dig`, `nslookup`, `host`, `getent` and `ping` with an outside name are held for `ssh_confirm`.
- **Runs at once:** home addresses (`192.168.1.x`) and the names in `hosts.yaml`, and the fixed checks (`vpn`,
  `internet`, `dns` without a target), which always ask the same addresses.
- **The approval card** shows the full URL first and Hermes's reason last. URLs over 300 characters and commands over
  1200 are refused, because you couldn't read them in full. If the card can't show everything, it only offers Deny.
- **What this doesn't solve:** the tool server has no login, so anything else that runs inside the cluster can call it
  directly, `ssh_confirm` and `web_confirm` included. And the tap itself is applied by kagent: the server trusts that
  `web_confirm` and `ssh_confirm` only arrive after you allowed them. An approved name is looked up twice (once to check
  it isn't an internal address, once to connect), and an approved command can do whatever it says, so read the card.
  The folder rule reads the command's text only: a script file, a link with an innocent name, a path built from
  variables or a raw disk (`/dev/sda`) can still reach a login file, so those only wait for your tap.
  Logs can hold passwords too; `redact()` hides the usual shapes, not all of them.

</details>

## Web tools

`web_read` fetches pages as short plain text; `http_request` is curl for URLs and APIs. Home addresses answer at once; every request outside the home network, and all sending (`http_send`), needs your Allow.

<details>
<summary><b>Details</b></summary>

- `web_read` (in `ssh-mcp/server.py`) is for public pages, one tap each. It returns plain text capped at 6000
  characters, and `find=` returns only the matching lines. Measured: the Hacker News front page is
  4 KB as text against 47 KB (about 12k tokens) as a Playwright snapshot, and Wikipedia is 638 KB as a
  snapshot. A snapshot that size overflows the 16k context, so `browser_snapshot` is not bound.
- `http_request` is curl for Hermes: `http_request(url, method="GET"|"HEAD"|"OPTIONS", headers, timeout, max_chars)`
  returns the status line, time in ms, a few useful headers, and the body (JSON pretty-printed, HTML as
  text, binary not shown), capped at 3000 characters by default. It follows redirects at home and within an
  approved site (any other hop is held), checks every hop
  against the same address rules as `web_read` (only public addresses and the home LAN are allowed;
  loopback, cluster, docker and other private networks are not, and an IPv4 address wrapped in IPv6 is
  checked as IPv4), and drops auth headers when a redirect leaves the first host. Header values Hermes
  sends are never echoed, cookie and auth headers in the reply show as `[hidden]`, and the body goes
  through the same `redact()` as GitHub issues. `http_send` does POST / PUT / PATCH / DELETE the same way,
  doesn't follow redirects, and is bound with `requireApproval: true`, so the owner gets Allow / Deny first.
- Playwright (`browser_navigate`, `browser_find`) is for looking at a JavaScript web UI. kagent sets approval per
  tool, not per address, so `browser_navigate` needs a tap for home pages too. For "is it up?" Hermes uses
  `http_request` on the home address instead, which needs none. Hermes can't click or type: `browser_click`,
  `browser_type` and the other Playwright tools are not bound, to keep his tool list short (see "Keep the load small").

</details>

## GitHub tools

Read-only GitHub tools for commits, files, issues, PRs and Actions, with a few quirks of the 8B model worked around.

<details>
<summary><b>Details</b></summary>

- Bound tools: get_commit, get_file_contents, search_code, list_issues, issue_read, list_pull_requests,
  pull_request_read, actions_list. The server is read-only, so it has no write tools.
- `list_commits` is not bound. The 8B model always turned "last 5 commits" into `since="5"`, an
  invalid argument, then fetched all 30 commits (28 KB) and lost the turn. `recent_commits(n)` replaces it.
- Issues take `state="OPEN"` (uppercase); pull requests take `state="open"` (lowercase).

### GitHub tools missing ("Bad Request" on initialize)

If `kubectl -n kagent get remotemcpserver github` isn't Accepted and the controller logs
`calling "initialize": sending "initialize": Bad Request`, the `authorization` value in Secret `github-mcp`
is badly formatted. GitHub answers 400 ("Authorization header is badly formatted") for a doubled
`Bearer Bearer`, a stray newline or quotes, or a value that isn't a GitHub token. A wrong or expired token gives
401 instead. Hermes then runs without its GitHub tools ("failed to discover MCP tools; omitting toolset").
Check the shape without showing the token:
`kubectl -n kagent get secret github-mcp -o jsonpath='{.data.authorization}' | base64 -d | sed -E 's/[A-Za-z0-9_]{5,}/<tok>/g' | od -c | head`
(it should read `B e a r e r   < t o k >` with no `\n`). Recreate it with one `Bearer `:
`read -rsp 'GitHub token: ' T && kubectl -n kagent create secret generic github-mcp --from-literal=authorization="Bearer $T" --dry-run=client -o yaml | kubectl apply -f -; unset T`
then copy it to `hermes-tools` again (below) so `file_issue` uses the same token.

</details>

## Filing GitHub issues

`preview_issue` shows the issue; `file_issue` opens it after your Allow, from a fixed template.

<details>
<summary><b>Details</b></summary>

- `preview_issue` (no approval) and `file_issue` (needs Allow) take short fields: title, summary, steps,
  expected, actual, suggested_fix, area (bot/media/network/storage/hermes/other), severity
  (low/medium/high), container and host. The server builds the body from a fixed template: Summary,
  Where (area, host, container, the Pi's git HEAD, time), Evidence, Steps, Expected vs actual,
  Suggested fix and a footer. Empty sections are left out.
- Evidence is collected by the server, not the model. For a container it adds `docker ps` and
  `docker logs --tail 40`. For area=bot it adds the gsbot journal (errors first, then the last 15
  lines). Everything is redacted (Telegram/GitHub/Bearer tokens, password=/token=/api key values,
  WireGuard keys, URL passwords) and the body is capped at 6 KB.
- Titles are prefixed `[area]`, must be 8-80 characters, and vague ones ("bug", "error") are refused.
  An open issue with the same title is returned instead of making a duplicate. Labels area, severity
  and `hermes` are created if missing.
- It posts through the GitHub REST API with the **same token the GitHub MCP uses** (Secret
  `github-mcp`, key `authorization`). Secrets can't be read across namespaces, so the one in
  `kagent` is copied once into `hermes-tools` (the value never shows on screen). The token needs
  Issues read/write on this repo. Without it, `file_issue` only returns the draft and says
  "token missing". After changing the token, run the copy again:

  ```bash
  kubectl -n kagent get secret github-mcp -o jsonpath='{.data.authorization}' | base64 -d |
    kubectl -n hermes-tools create secret generic github-mcp --from-file=authorization=/dev/stdin \
      --dry-run=client -o yaml | kubectl apply -f -
  kubectl -n hermes-tools rollout restart deploy/hermes-ssh
  ```
- The kagent harness also gives Hermes sandbox tools (read_file, write_file, edit_file). They
  run in its own empty sandbox, not on the Pi or GitHub. Hermes once "opened" an issue with a
  sandbox `echo`, which is why the prompt now says an issue exists only after `filed: #N <url>`.
- **No bash in the sandbox** (`config.runtimeDefaults.builtinTools.disableBash` in
  `kagent/kagent-values.yaml`, for every agent). The agent runtime and its sandbox tools share one
  gVisor sandbox, and on 2026-12-13 a `wget` from Hermes's bash reached the tool server
  (`hermes-ssh.hermes-tools:8000`) directly and got its answer. The tool server has no login and
  `requireApproval` is applied by the runtime, so bash could have called `ssh_run` (now `ssh_confirm`),
  `restart_container` or `http_send` without the owner's tap. A token wouldn't close it: whatever the
  runtime sends, bash in the same sandbox can read. Without bash, the model reaches the network only
  through the tool server's web tools, whose address filter blocks cluster addresses.
  New installs pick the setting up from `kagent-values.yaml`. On a running install, apply it once:

  ```bash
  V=$(helm -n kagent get metadata kagent -o json | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])')
  helm show values oci://ghcr.io/kagent-dev/kagent/helm/kagent --version "$V" | grep -A4 'builtinTools:'   # must list disableBash
  helm upgrade kagent oci://ghcr.io/kagent-dev/kagent/helm/kagent --version "$V" -n kagent --reuse-values \
    --set config.runtimeDefaults.builtinTools.disableBash=true --wait --timeout 10m
  kubectl -n kagent rollout restart deployment/kagent-controller
  ```

  A kagent session keeps the runtime it started with, so conversations from before the upgrade still
  have bash. Right after it, send `/hermes new` in Telegram (and again after switching to the Coder),
  and don't answer Hermes messages from before the upgrade (a reply resumes that old conversation).
  Check, in the fresh conversation: ask Hermes to run `echo hi` with its bash tool; it should say it has
  no bash tool. If it still has one, raise `HERMES_SNAPSHOT_GENERATION` in `manifests/03-harness.yaml`
  so kagent builds a fresh sandbox snapshot.

</details>

## GitOps (Argo CD)

Argo CD syncs `hermes/manifests` from `main`. Hand-made Secrets stay out of git and Argo never touches them.

<details>
<summary><b>Details</b></summary>

- `argocd/hermes-app.yaml`: Application `hermes` syncs `hermes/manifests` from main (automated,
  selfHeal, no prune). It lives outside `manifests/` so it does not manage itself.
- The repo is read through a read-only deploy key whose private half exists only in the Argo
  Secret `repo-homelab-as-code`. The installers keep it in `~/.ssh/argocd_homelab-as-code_ed25519` and reuse it on every OS of the PC. Hand-made Secrets (`hermes-ssh-key`, `github-mcp` in kagent and its copy in hermes-tools)
  are not in git and Argo never touches them.
- `00-ollama-bridge.yaml` has no EndpointSlice (Argo excludes those by default, so a rebuilt cluster
  had none): the ExternalName Service points at `host.minikube.internal` instead. An old EndpointSlice
  `ollama-host` left in a cluster does nothing; `kubectl -n ollama delete endpointslice ollama-host` removes it.
- UI: `kubectl -n argocd port-forward svc/argocd-server 8090:443`, then https://localhost:8090 (user
  admin; password from Secret `argocd-initial-admin-secret`).

</details>

## Checks on the PC instead of GitHub's minutes

The everyday GitHub checks run on runners on the PC (`ci/install-ci-runner.sh`, label `pc-ci`), so they
don't use the repo's paid Actions minutes. PC off: they wait until it's back, for up to 24 hours. After that GitHub cancels them, and you
re-run them from the PR's Checks tab. With NpuLaptop off, the `scripts` check also goes to these runners (`PC_CI`), not the Pi's one runner.

GamingPC (the gaming PC) dual-boots, so it gets the runners in both OSes, and the checks run on whichever
one is booted. Both sets carry the same labels; their names differ (`pc-ci-<host>-1` in WSL,
`pc-ci-<host>-<distro>-1` on native Linux), so one OS never takes over the other's runners. The set for the OS
that's off shows as offline on GitHub, which is fine. Once in each OS, from the repo folder:

- **Native Linux (Omarchy, Pop!_OS, Ubuntu):** `git pull && sudo bash hermes/ci/install-ci-runner.sh` (installs
  what it needs with apt or pacman). The runners start at boot by themselves, before anyone signs in.
- **Windows (WSL):** the same command inside WSL. WSL only runs while something keeps it up, so once, in an
  Administrator PowerShell on Windows:

```powershell
powershell -ExecutionPolicy Bypass -File hermes\wsl\keep-wsl-running.ps1
```

It ends with `OK WSL <distro> stays running`, and from then on WSL starts at Windows startup. Check it any time
with `-Status` (the distro should say `running`); `-Remove` takes the task away.

GitHub drops a runner that's been offline for 14 days. Booted into one OS that long? The other OS's runners
fail to start until you run `sudo bash hermes/ci/install-ci-runner.sh --reregister` there (asks for a new token).

<details>
<summary><b>Details</b></summary>

- Why: on 2026-12-13 the repo had used up its free Actions minutes (over 1,000 runs that month, mostly
  `checks` and `ai-review`), and every hosted job stopped before it started.
- On the PC: `checks` (Helm, Terraform, PowerShell 7), `Bot compiles`, `docs-sync` and the Pi deploy request.
  These are optional for a merge: if the PC is off for 15 minutes, the gate skips them and says so. The crucial
  checks (scripts tests, bot tests, Pi-hole, `picc`) and `ai-review` with its gate moved to the Pi's runners
  (README → "PR tests on the Pi"). Still on GitHub's runners:
  `hermes-image` and `Compose smoke test` (they need Docker) and `PowerShell scripts parse`
  (needs Windows PowerShell 5.1). While GitHub refuses jobs for billing they run on the PC's runners as far as
  they can (no Docker or Windows there; the rest waits, and `hermes-image` fails on `main` because no image was built), see README → "PR tests on the Pi".
- Set it up once, inside WSL or on native Linux, from the repo folder: `sudo bash hermes/ci/install-ci-runner.sh` (asks for a
  runner token: GitHub → Settings → Actions → Runners → New self-hosted runner). It installs `uv`,
  `pwsh`, `gh` and `jq` (apt in WSL, Ubuntu or Pop!_OS, pacman on Arch/Omarchy), and 3 runners (`--count 2..6`). Already set up
  before the Dependabot runners existed? Run it again without `--refresh` (it asks for a token) to add them. `--refresh` rewrites the hooks, the firewall rule and the services, `--remove` takes them
  away. After a change to the installer, run it again with `--refresh`.
- Why not runners in minikube (Actions Runner Controller) so one setup covers both OSes: minikube would still
  have to run in each OS, ARC keeps a GitHub App or token with admin rights on the repo stored on the PC for
  good, its job pods need Docker-in-Docker (close to root) for anything Docker, and it holds memory on a
  gaming PC all day. The same locked-down systemd runners in each OS need only a one-time token, use nothing
  while idle and start at boot.
- NpuLaptop (the NPU laptop): `sudo bash hermes/ci/install-ci-runner.sh --pad` instead. It sets up 2 runners with
  label `pad-ci`, for the `scripts` check only (no Dependabot runners). The Pi's CI switch sends that check there
  while they're online (README → `PAD_CI`).
- These run pull-request code (yours and Claude's), so they're locked down: their own user
  `pcci` with no sudo, docker or kubeconfig; your home and `/mnt` hidden; read-only system; 2 GB
  memory each; no LAN (10.x, 172.16-31.x, 192.168.x are blocked except DNS, so no minikube, Windows,
  Ollama or Pi); no local services either (a firewall rule rejects their connections to the PC's own
  ports 1-32767, such as the kagent UI 8082, Hermes 18083 and hermes-status 18084; tests' own
  servers on random ports still work); and root-owned hooks (`/etc/pcci/`) that refuse fork PRs,
  Dependabot's PRs, pushes to other branches and `hermes-health.yml`, and clear each runner's
  downloaded actions, tools and caches around every job. The internet stays open (GitHub, PyPI, the
  review models).
- Dependabot's PRs bring in outside code, so they run on runners of their own (label `pc-ci-dep`, 3 by
  default, `--dep-count 2..6`), set up by the same script with the same sandbox and firewall rule.
  Each has its own user (`pcdep-1`, ...) and runs one job, then stops; before it starts again its home
  is wiped and the runner is copied back from a clean root-owned copy (`/var/lib/pcdep`), so nothing
  one job leaves behind reaches the next. They start by themselves, no approval (`runs-on` picks by PR
  author; the `pc-ci` hook refuses Dependabot's PRs, `/etc/pcdep/job-started.sh` takes nothing else).
  Each job downloads its Python and packages again. They don't update themselves: when GitHub says the
  runner version is too old, run the script with `--remove`, then again to install fresh ones.
- The Pi deploy request goes to `PI_WEBHOOK_URL`. If that's a LAN address the block stops it; the
  workflow then says so on Telegram and the Pi's own 5-minute check deploys anyway.

</details>

## Health check after each deploy

A GitHub runner on the PC (`ci/install-pc-runner.sh`, label `hermes-pc`) runs `hermes-health.yml`: after each
Argo CD sync it checks Hermes is Ready and times one question, and every hour it tells you on Telegram
when Hermes goes down or comes back.

<details>
<summary><b>Details</b></summary>

- Why on the PC: only the PC sees minikube. The Pi's runner can't reach the LAN (on purpose: it runs PR code).
  On 2026-12-11 minikube lost internet, the agent didn't come back after a sync, and nothing said so for a day.
- Set it up once, inside WSL or on native Linux, from the repo folder: `sudo bash hermes/ci/install-pc-runner.sh` (asks for a
  runner token: GitHub → Settings → Actions → Runners → New self-hosted runner). `--remove` takes it away.
- Only `hermes-health.yml` from `main` runs there: the workflow has no pull_request trigger, the job checks
  the ref, and the runner's root-owned hook (`/etc/hermes-ci/job-started.sh`) refuses anything else.
  The runner's user `hermesci` has no sudo, docker or kubeconfig: it reads hermes-status (127.0.0.1:18084)
  and asks one question over A2A (127.0.0.1:18083), like the Pi's bot does. On native Linux it uses this
  PC's LAN address instead (:8084 and :8083). Its service can't see the
  Windows drives (`/mnt/c` and the rest of `/mnt` are hidden, except WSL's
  `/mnt/wsl/resolv.conf` when `/etc/resolv.conf` links to it, so DNS still works).
- After a merge that changes `hermes/manifests` (or after `hermes-image` pins a new tool image, also from a manual run) it waits up
  to 15 min for Argo CD to sync that commit, then sends `🚀 Hermes after deploy abc1234: answered … in 14 s`.
- Every hour (`:17`): quiet while healthy. Down = hermes-status not answering, minikube or the `hermes`
  agent not Ready, kagent / hermes-tools pods not ready (or none), Argo CD sync `Unknown`, health `Degraded` or
  its app unreadable, or the test question failing (the A2A task failing, or no answer within 5.5 min).
  It looks 4 times, 3 min apart, before saying so (rollouts, a PC that just booted), then sends 🩺 once,
  again every 12 h while it lasts, and ✅ when it's back. Once a day it times the question too (🐢 over 120 s;
  ⚠️ when Hermes answers but the answer fails the question's check, which isn't counted as down);
  while Hermes is down it asks every hour, so ✅ only comes once Hermes answers again.
- Model not reachable (`connection refused`, `503`): the alert also names the broken hop and the fix:
  Ollama on Windows (or Ollama on this PC, natively), the relay in WSL (`hermes-ollama-relay`), or the bridge
  redirect (`hermes-ollama-redirect`).
- It fixes that link itself first. Every hour it checks Ollama (on Windows, or on this PC natively) and the relay in WSL (two HTTP GETs), and
  when one is down, or the question fails on the model, it asks the root helper `hermes-heal`
  (`ci/hermes-heal.sh`) to start the `Hermes Ollama` task, restart the relay or restart the redirect, waits up to
  2 min, checks again and asks the question again. No message when that works (it's in the run's summary and
  `fixes` in the state file); the 🩺 alert comes only when it didn't, with what was tried.
  The runner still has no sudo: the helper listens on `/run/hermes-heal.sock` (group `hermesci` only), takes
  one of four words (`relay`, `redirect`, `ollama`, or `host` on native Linux: restarts `ollama.service`), runs one fixed command for it, at most once per 10 min,
  from a root-owned copy in `/usr/local/libexec/hermes-heal`. Install or update it after a change:
  `sudo bash hermes/ci/install-pc-runner.sh --refresh`. Its log: `journalctl -u 'hermes-heal@*'`.
- The question is `who-are-you` from `evals/questions.json` (no tools, cheap), in a fresh conversation.
  Timings and state: `~hermesci/.cache/hermes-health/state.json` (last 30). Run by hand:
  `python3 hermes/ci/hermes-health.py --help`.
- Watch a run live: GitHub → Actions → hermes-health → the run → `Hermes health` step. It prints a line at
  each step: every 20 s while it waits for Argo CD (which commit Argo CD is on, sync and health, minutes
  waited), each look, when it asks the question, and how long the answer took.
- Telegram uses the repo secrets `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`; without them the run is
  still red on GitHub when Hermes is down. A message Telegram doesn't take goes out on the next run
  (marked late; dropped after a day). PC off: the run waits, and a newer one replaces it.

</details>

## Things learned (8B model limits)

What works and what doesn't with an 8B model: explicit checks, no report templates, retries on tool calls printed as text.

<details>
<summary><b>Details</b></summary>

- Tell it exactly which check answers which question (the examples in `04-agenttemplate.yaml`). It
  follows "run check X" well but is bad at choosing checks on its own.
- A fill-in report template made it skip tools and invent results, so there is no template.
- It sometimes prints a tool call as JSON instead of making it. The prompt says not to; the bot
  should also retry once when a reply is just a tool call.
- Simple tools with one obvious argument (`restart_container(container)`) work far better than
  free-form `ssh_run`.
- `remove_media` only accepts a path that `library` printed in the last 30 minutes. Folder names
  include the year, so guessed paths are refused.

</details>

## Measure it

`hermes/evals/run_evals.py` asks fixed questions and scores the answers. Run it after any model or prompt change.

<details>
<summary><b>Details</b></summary>

`hermes/evals/run_evals.py` asks Hermes a set of fixed questions (`questions.json`), each in a fresh chat, and checks that it
called the right tools, stayed short on chat questions, and didn't use filler
or leak its `<think>` text. Approval requests are always denied, so a run never changes the Pi. Run it
from the Pi or the PC after any change to the model or the prompt, and compare the score:

```bash
python3 hermes/evals/run_evals.py --url http://192.168.1.2:8083            # all, ~1 min per question
python3 hermes/evals/run_evals.py --url http://192.168.1.2:8083 --only raid,crash
python3 hermes/evals/run_evals.py --url http://192.168.1.2:8083 --no-think off   # every ask thinks (the "before")
```

Quick asks (marked ⚡) go out the way the bot sends them, without the thinking step (see "Keep the
load small").

Each line also shows the tokens Hermes read and wrote in his largest model call and how many tool
calls he made; the last lines give the medians, his **fixed load** and the quick asks' median time (the tokens read for "who are
you?", which needs no tools: his instructions plus every bound tool's description). Compare these
numbers before and after a change. Answers and numbers are saved to `hermes/evals/results-<time>.json`
(git-ignored). Add a question to `questions.json` whenever Hermes gets something wrong in real use.

</details>

## Keep the load small

Hermes reads his whole prompt and every bound tool's description on every model call, so each tool
and each prompt line costs time on the 8 GB GPU and room in the window. Bind only what he uses.

<details>
<summary><b>Details</b></summary>

- 2026-12-27: `browser_navigate` needs a tap now (kagent approves per tool, not per address). "Is Jellyfin up?"
  uses `http_request` on the home address instead, no tap. `web_confirm` sends a held outside request.
- 2026-12-12: unbound the browser tools nothing used (`browser_navigate_back`, `browser_wait_for`,
  `browser_take_screenshot`), the approval-gated `browser_click` / `browser_type`, and GitHub's
  `list_branches`. Hermes keeps `browser_navigate`, `browser_find` and `browser_close` for "is the web
  UI up?".
- Estimated from the files (not measured): the prompt is about 7k tokens and his own tool descriptions
  about 4k, so roughly half of the then 32k window went before your message. Run the evals to get the real
  fixed load.
- 2026-12-12: moved the topic playbooks (containers, storage, network, GitHub, web and the rest) out of
  the prompt into `ssh-mcp/playbooks/`, read with `playbook(topic)`. The prompt went from about 28k
  to 14k characters (about 3.5k tokens less on every model call). It keeps who he is, how he talks
  and thinks, the quick routes, approvals, restart rules, the safety rules for each topic and a
  one-line index of the playbooks. The cost is one extra tool call the first time a chat touches a
  topic. Compare the evals' "fixed load" and median time before and after.
- 2026-12-13: two changes for "2 minutes for `echo hi`". Ollama now keeps the model loaded for 24 h
  (`OLLAMA_KEEP_ALIVE=24h`; the default 5 min meant most chats started with a 6-9 s load and a cold
  read of the whole prompt). `num_ctx` went from 32k to 16k, so the whole model stays on the GPU and
  he writes faster (his thinking is most of each reply's time). `/ai` and autodiag no longer reload
  his model with another context size when they borrow it. Apply the keep-alive on the PC without
  reinstalling: in PowerShell `[Environment]::SetEnvironmentVariable("OLLAMA_KEEP_ALIVE","24h","User")`,
  then restart Ollama so it reads it. The window you set it in doesn't see it yet, and the desktop
  app takes its settings from the window that starts it, so set them there too:

  ```powershell
  $env:OLLAMA_KEEP_ALIVE="24h"; $env:OLLAMA_HOST="0.0.0.0:11434"; $env:OLLAMA_FLASH_ATTENTION="1"; $env:OLLAMA_KV_CACHE_TYPE="q8_0"
  Stop-Process -Name "ollama*" -Force
  # installed by hermes/wsl/install.ps1: the scheduled task; installed by hand: the Ollama desktop app
  if (Get-ScheduledTask -TaskName "Hermes Ollama" -ErrorAction SilentlyContinue) { Start-ScheduledTask -TaskName "Hermes Ollama" }
  else { Start-Process "$env:LOCALAPPDATA\Programs\Ollama\ollama app.exe" }
  Start-Sleep 5; Invoke-RestMethod http://127.0.0.1:11434/api/version
  ```

  `/hermes status` then shows `qwen3.5:9b (6.7 GB, 84% on GPU)` after his next reply. (On 2026-12-13
  the PC had no "Hermes Ollama" task, so the task-only restart left Ollama stopped.)
- 2026-12-17: quick asks skip qwen3's thinking step. For a short status check or lookup ("is jellyfin up?",
  "what's downloading?", "help", "did my merge deploy?") the bot ends the message with qwen3's
  `/no_think` switch, so he calls the tool and answers without the long reasoning pass first.
  Troubleshooting ("why", "stuck", "crashing", "restart", opinions, anything over 12 words or on
  several lines) keeps thinking on: those asks end with `/think`, so an earlier `/no_think` in the
  same chat doesn't carry over. The list
  lives in `scripts/gsbot/hermes_quick.py`; the bot hides the switch in job cards and chat titles,
  and only adds it where the model can use it (a qwen3 model, or a ModelConfig whose host is `think-switch`; see 2026-12-22). `HERMES_NO_THINK=off` in the bot's
  `.env` turns it off. Compare with the evals: `--no-think off` is the "before" (every ask thinks),
  a default run the "after"; the last lines give quick asks' median time apart from the rest.
- 2026-12-19: Hermes moved from `qwen3:8b` (16k, 100% on the GPU) to `qwen3.5:9b` at 24k — the
  Coder's model and settings, so both agents share one loaded model and switching agents no longer
  reloads. He keeps the first-try tool-choice edge measured above (18/18 vs 12/18), but he thinks
  on every ask now: qwen3.5 has no `/think`/`/no_think` soft switch, so quick status asks got
  slower. Watch the evals' quick-ask median after the switch; if status checks feel slow, the
  rollback above is one ModelConfig edit (and `/no_think` comes back with it).
- 2026-12-22: quick asks skip thinking again, on qwen3.5. Ollama decides thinking per request (its
  `think` field, on by default for qwen3.5), and kagent never sends it, so Hermes's ModelConfig now
  points at `think-switch` (`think-switch.hermes-tools.svc:11434`, in `02-ssh-mcp.yaml`) instead of
  Ollama. The bot marks quick asks `/no_think` and the rest `/think` as before; the proxy removes the
  marks and sends a quick ask (and the tool calls that follow it) with `"think": false` and Qwen's
  non-thinking sampling (temperature 0.7, top_p 0.8; `THINK_OFF_OPTIONS` in its Deployment, `{}` keeps
  the ModelConfig's). Everything else thinks as before. The Coder still talks to Ollama directly and
  gets no marks. Measure it with the evals: `--no-think off` (every ask thinks) is the "before", a
  default run the "after". Back out: Hermes's host back to `http://ollama.ollama.svc.cluster.local:11434`.
  Why not more context or less memory: flash attention and the q8_0 cache are already on, and the
  context isn't what spills to the CPU (16k: 6.5 GB, 85% on the GPU; 24k: 6.7 GB, 84%; see "Context
  window"). qwen3.5's attention is mostly linear, so a longer chat costs little memory; the ~6.6 GB
  model (with its vision part) is what doesn't fit beside what the GPU keeps for itself.
- 2026-12-22: empty answers with thinking on. The owner's eval runs that day (on qwen3.5, through
  think-switch): with every ask thinking, 13 of 24 answers came back empty, mostly after a tool call;
  the default run had 3 empty, all thinking asks. The Dec 17 run on qwen3:8b had none. Asked directly,
  Ollama answered every time, so the reply was likely all thinking (or a tool call written inside the
  thinking), which kagent drops (`go/adk/pkg/models/ollama_adk.go` reads only `content` and
  `tool_calls`). think-switch now holds back thinking-only chunks and, when an answer ends with nothing
  else, asks once more with thinking off; its log shows each call's sizes, so the next eval run says
  whether that was the cause.
- Next idea: merge overlapping checks.

</details>
