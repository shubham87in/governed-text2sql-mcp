# Model comparison

- Golden set: `evals/golden.yaml` (10 cases, sha256 `375038b68e51`)
- Generated: 2026-12-13T17:35:34Z
- Prices: `evals/prices.yaml`, maintained by hand; cost is only computed for models that ran
- Latency: wall-clock time of each model call (tool execution excluded), nearest-rank p50/p95

| Model | Status | Accuracy | Cost per run | Tokens in / out | p50 latency (ms) | p95 latency (ms) |
|---|---|---|---|---|---|---|
| `mock` | run | 100% (10/10) | $0.0000 (mock) | 0 / 0 | 0.033 | 0.595 |
| `anthropic:claude-opus-5-5` | skipped: no key (ANTHROPIC_API_KEY not set) | – | – | – | – | – |
| `anthropic:claude-sonnet-5-5` | skipped: no key (ANTHROPIC_API_KEY not set) | – | – | – | – | – |
| `anthropic:claude-haiku-4-5` | skipped: no key (ANTHROPIC_API_KEY not set) | – | – | – | – | – |
| `openai:gpt-5` | skipped: no key (OPENAI_API_KEY not set) | – | – | – | – | – |
| `gemini:gemini-2.5-pro` | skipped: no key (GEMINI_API_KEY or GOOGLE_API_KEY not set) | – | – | – | – | – |
