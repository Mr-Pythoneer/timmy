# Tool calling — 2026-12-20-mlx

39 cases (`eval/toolcall/cases.yaml`), automatic checks, llama.cpp 1.1.1 router, q8 KV. Thinking-off configs run each case twice (seeds 42, 43); thinking-on once.

| config | overall | simple | parallel | sequential | no_tool | edge | median s/case | leaked calls | bad JSON |
|---|---|---|---|---|---|---|---|---|---|
| qwen3.5-4b:off@mlx | **100%** | 100% | 100% | 100% | 100% | — | 7.22 | 0 | 0 |

## Failures

**qwen3.5-4b:off@mlx** (0):

