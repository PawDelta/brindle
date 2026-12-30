# Local runtime: tool-call test (2026-12-27)

One `read_file` tool call per model, on `llama-server --jinja -c 32768` from
Homebrew llama.cpp (build b13368-7b923e60a), Apple M5 Ultra, 96 GB.

- qwen3.8-27b: pass (`ggml-org/Qwen3.8-27B-GGUF:Q4_K_M`, about 42 tokens/s)
- qwen4-35b: pass (`ggml-org/Qwen4-35B-A3B-GGUF:Q4_K_M`, about 98 tokens/s)

The speeds come from one short request each and are not a benchmark. This shows
tool calling works, not how well either model codes.
