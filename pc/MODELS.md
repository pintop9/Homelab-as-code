# Local model options for this PC

The checked-in setup describes an RTX 4060 laptop GPU with 8 GB VRAM. `qwen3.5:9b` is the current
Coder model and is measured in this repo at about 6.7 GB VRAM with a 24K context. Keep it as the
baseline until another model wins on the PC's actual agent tasks and tool calls.

## First candidate: MiMo-V2.6-Distill-Qwen-9B

[Ollama lists Xiaomi's MiMo-V2.6 Distill Qwen 9B](https://ollama.com/library/mimo-v2.6) as a code and
agent model with thinking and tool use. It is fine-tuned from Qwen3.5-9B, so it is a focused
alternative rather than a different architecture. The Ollama library lists a 6.6-8.7 GB download
and up to 256K context. That leaves little room on an 8 GB GPU for the KV cache at long context;
expect to test a shorter context or some CPU offload.

[Xiaomi's model card](https://huggingface.co/XiaomiMiMo/MiMo-V2.6-Distill-Qwen-9B) reports gains over Qwen3.5-9B on several agent benchmarks: SWE-bench
Verified 60.0 to 61.1, SWE-bench Pro 32.0 to 44.6, Terminal-Bench 2.1 27.0 to 37.1, and
Toolathlon-Verified 25.9 to 35.2. These are vendor-reported results and may not predict this PC's
Ollama quantization, response speed, tool-call format, or performance on Hermes tasks.

Try it without replacing the current model:

```powershell
ollama pull mimo-v2.6:9b
ollama run mimo-v2.6:9b
```

Compare it with `qwen3.5:9b` on the same prompts and context size. Include repository code changes,
diagnostic reasoning, and multi-step tool calls. Record answer quality, tool-call success, VRAM use,
tokens/second, and whether it falls back to system RAM. Only switch the Coder ModelConfig after it
performs better on those tasks without excessive slowdown.

## Larger models

[Ollama lists Qwen4 35B-A3B](https://ollama.com/library/qwen4) at about 36-37 GB and
[Qwen3.6 27B](https://ollama.com/library/qwen3.6) at about 18-19 GB. They
are not sensible GPU-resident models for this 8 GB card; CPU/GPU offload may run them if system RAM
is ample, but response speed will likely suffer. [Granite 4.2 8B](https://ollama.com/library/granite4.2)
is another compact tool-use model (about 5.3 GB in Ollama) worth a local comparison if MiMo uses too much VRAM, but the available
evidence does not establish it as a better coding agent than Qwen3.5.
