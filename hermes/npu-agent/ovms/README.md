# the NPU agent's model: Phi-4-mini on the laptop's NPU

NpuLaptop (Intel Core Ultra 7 155U, "AI Boost" NPU, arch NPU37XX). OpenVINO Model Server (OVMS) serves
the model with an OpenAI-compatible API; `../01-modelconfig.yaml` points kagent at it.
Everything lives in `%USERPROFILE%\hermes-npu` (not in git): the server, the model, the NPU compile cache.

## What works on this NPU (measured 2026-12-12)

| Build | On the NPU |
|---|---|
| `OpenVINO/Phi-4-mini-instruct-int4-ov` (official, group-wise int4) | Doesn't compile: `Unsupported DequantizeOp` on NPU37XX |
| `OpenVINO/Phi-4-mini-instruct-int8-ov` (official) | Compiles, unusable: ~130 s for "Say hi"; once hung the driver (`ZE_RESULT_ERROR_DEVICE_LOST`) |
| self-built channel-wise symmetric int4 | Fast, but bad at the tool-call format |
| **self-built channel-wise symmetric int4 + AWQ + scale estimation** | **Used.** Tool calls 5/5 with `chat_template.jinja` |

Speed with that build (4,096-token window): first word after ~6 s for 1-2k-token prompts and ~10 s
for 3k, then ~9 tokens/s. The NPU does the work (~96%); the CPU stays nearly idle.

## Build it (once, ~45 min; needs ~12 GB free during the conversion)

```powershell
$R = "$env:USERPROFILE\hermes-npu"
# 1. OVMS for Windows (official release; check the .sha256 next to the zip)
#    https://github.com/openvinotoolkit/model_server/releases  ->  ovms_windows.zip, unzip into $R (gives $R\ovms)
# 2. Conversion tools in a private venv (Python 3.13; not system-wide)
py -3.13 -m venv "$R\venv"
& "$R\venv\Scripts\python.exe" -m pip install torch --index-url https://download.pytorch.org/whl/cpu
& "$R\venv\Scripts\python.exe" -m pip install "optimum-intel[openvino,nncf]" datasets
# 3. Microsoft's weights -> channel-wise symmetric int4 with AWQ (data-aware; this is what makes tool calls work)
$env:HF_HOME = "$R\hf-cache"
& "$R\venv\Scripts\optimum-cli.exe" export openvino -m microsoft/Phi-4-mini-instruct `
  --task text-generation-with-past --weight-format int4 --sym --group-size -1 --ratio 1.0 `
  --awq --scale-estimation --dataset wikitext2 "$R\ovms\models\local\Phi-4-mini-instruct-int4-cw-awq-ov"
```

Versions that worked: OVMS 2026.5.1, openvino 2026.5.1, optimum-intel 2.4.0, nncf 3.5.0, torch 2.15.0+cpu.
Afterwards `hf-cache\` (7 GB) and `venv\` (1.4 GB) are only needed to rebuild.

Then `hermes/wsl/install.ps1 -NpuAgent` copies `chat_template.jinja` into the model folder, writes its
`graph.pbtxt` (`ovms --configure ... --target_device NPU --tool_parser phi4 --max_prompt_len 8192`)
and registers `start-ovms.ps1` to run at logon.

## Why the chat template is ours (`chat_template.jinja`)

Starts from OpenVINO's tool-aware Phi-4-mini template, with three changes. Without each one the
model's tool calls broke on this build:
- Microsoft's original template only shows tools attached to the system message, not the request's
  `tools`, so the model never saw them.
- One example line: `functools[{"name": ..., "arguments": {...}}]`. Without it the model wrote
  `functs[` or a stray `)` after `]`, and OVMS's `phi4` parser rejected the whole reply (HTTP 500/400).
- Tool results are shown as a user message ("Result from the function call: ..."). As `<|tool|>`
  (the tag Phi uses for tool *definitions*) the model called the tool again instead of answering.
Tools are written as compact JSON (not `indent=4`) to save prompt tokens.

## Prompt window

The NPU compiles for a fixed maximum prompt (`--max_prompt_len`). Hermes's prompt (~1k tokens) plus
its 10 tool definitions plus kagent's own tools plus the chat must fit, so it's 8,192 (4,096 was too
small). A longer window costs a longer first compile and more NPU memory, not speed on short prompts.

## Run it / check it

- Task Scheduler "NPU agent OVMS" runs `start-ovms.ps1` at logon (hidden). OVMS listens on every
  address, and the firewall lets in only WSL's adapter (rule "NPU agent OVMS (WSL)", for the agent in
  minikube) and the Pi (rule "NPU agent OVMS (Pi)", for the bot's daily backup check,
  `scripts/gsbot/backup_check.py`). So a new WSL address after a restart changes nothing for the Pi.
  `-Bind wsl` keeps the old WSL-adapter-only setup; while a `netsh` portproxy holds 8765 (an older
  hand-made relay), it stays on the WSL adapter too and says so in `start-ovms.log`.
  gRPC is on 127.0.0.1:8766 (Hyper-V reserves 9256-10155 on this laptop).
- A PC set up before the Pi rule: in an Administrator PowerShell, run step 4's firewall command that
  `install.ps1 -NpuAgent` prints when not elevated (it also deletes the old portproxy on 8765), then
  `Stop-ScheduledTask 'NPU agent OVMS'; Start-ScheduledTask 'NPU agent OVMS'`.
- From the Pi: `curl http://<NpuLaptop>:8765/v2/models/phi4/ready` (200 = ready).
- Logs: `%USERPROFILE%\hermes-npu\logs\ovms-npu-agent.log`, `start-ovms.log`.
- From WSL: `curl http://$(ip route | awk '/^default/{print $3}'):8765/v2/models/phi4/ready`
