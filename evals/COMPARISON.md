# Model comparison

- Golden set: `evals/golden.yaml` (36 cases, sha256 `78c98d086a9c`)
- Generated: 2026-12-13T17:45:58Z
- Prices: `evals/prices.yaml`, maintained by hand; cost is only computed for models that ran
- Latency: wall-clock time of each model call (tool execution excluded), nearest-rank p50/p95

| Model | Status | Accuracy | Cost per run | Tokens in / out | p50 latency (ms) | p95 latency (ms) |
|---|---|---|---|---|---|---|
| `mock` | run | 100% (36/36) | $0.0000 (mock) | 0 / 0 | 0.115 | 0.162 |

## Execution, refusal and clarification

| Model | Execution accuracy | Refusal correctness | Clarification precision | Clarification recall |
|---|---|---|---|---|
| `mock` | 100% | 100% | 100% | 100% |

## Accuracy by category

| Model | join | should_clarify | should_refuse | simple_metric | time_filter |
|---|---|---|---|---|---|
| `mock` | 100% | 100% | 100% | 100% | 100% |
