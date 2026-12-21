# Tool calling — 2026-12-20-mlx

39 cases (`eval/toolcall/cases.yaml`), automatic checks, llama.cpp 1.1.1 router with q8 KV (configs marked @mlx: mlx-vlm 0.8.5 server, 8-bit KV). Thinking-off configs run each case twice (seeds 42, 43); thinking-on once.

| config | overall | simple | parallel | sequential | no_tool | edge | median s/case | leaked calls | bad JSON |
|---|---|---|---|---|---|---|---|---|---|
| qwen3.5-4b:off@mlx | **97%** | 100% | 100% | 100% | 100% | 80% | 7.79 | 0 | 0 |

## Failures

**qwen3.5-4b:off@mlx** (2):
- x03 (rep 0): call not among acceptable ones — got web_search({"query": "Alex contact info"})
- x03 (rep 1): call not among acceptable ones — got web_search({"query": "Alex phone number contact"})

