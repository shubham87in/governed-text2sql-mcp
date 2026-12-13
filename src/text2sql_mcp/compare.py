"""Model comparison: run the eval's golden set across providers/models and tabulate the results.

For each model spec (`mock`, `anthropic:<model>`, `openai:<model>`, `gemini:<model>`):

- If the provider's API key isn't set, the model is listed as skipped and gets no numbers.
- Otherwise the same scoring as `make eval` (`evals.run`) runs on the same golden set, through a
  `MeteredRouter` that times every model call and sums the token usage the provider reported.

Cost per run is total input/output tokens × the per-1M-token prices in `evals/prices.yaml`
(a table the repo owner maintains by hand). The mock makes no API calls, so its cost is $0.
Latency is the wall-clock time of each model call (`router.route`), not SQL execution;
p50/p95 use the nearest-rank method over the per-question latencies of one run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .agent import Router
from .evals import build_service, load_cases, run
from .providers import Usage, make_router, missing_key, parse_spec
from .service import DataService

DEFAULT_MODELS = (
    "mock,anthropic:claude-opus-5-5,anthropic:claude-sonnet-5-5,anthropic:claude-haiku-4-5,"
    "openai:gpt-5,gemini:gemini-2.5-pro"
)


# Scored separately by `evals.score`: answers, refusals, and whether it asked when (and only when) it should.
SCORES = ("execution_accuracy", "refusal_accuracy", "clarification_precision", "clarification_recall")


class MeteredRouter:
    """Wraps a router; records latency and token usage of every `route` call."""

    def __init__(self, inner: Router) -> None:
        self.inner = inner
        self.name = inner.name
        self.latencies_ms: list[float] = []
        self.input_tokens = 0
        self.output_tokens = 0

    def route(self, question: str, context: dict[str, Any]) -> dict[str, Any]:
        start = time.perf_counter()
        try:
            return self.inner.route(question, context)
        finally:
            self.latencies_ms.append((time.perf_counter() - start) * 1000)
            usage = getattr(self.inner, "last_usage", None) or Usage()
            self.input_tokens += usage.input_tokens
            self.output_tokens += usage.output_tokens


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile: the smallest value with at least `pct`% of values at or below it."""
    if not values:
        raise ValueError("no values")
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)]


def load_prices(path: Path) -> dict[str, dict[str, Any]]:
    data = yaml.safe_load(path.read_text()) or {}
    prices: dict[str, dict[str, Any]] = data.get("models") or {}
    return prices


def run_cost(spec: str, input_tokens: int, output_tokens: int, prices: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Cost of one run of a model that *was actually run*. Never call this for a skipped model."""
    provider, _ = parse_spec(spec)
    if provider == "mock":
        return {"usd": 0.0, "basis": "mock: no API calls"}
    price = prices.get(spec)
    if price is None:
        return {"usd": None, "basis": f"no price for {spec} in prices.yaml"}
    usd = input_tokens / 1e6 * float(price["input_per_mtok"]) + output_tokens / 1e6 * float(price["output_per_mtok"])
    status = price.get("status", "verify")
    return {"usd": round(usd, 6), "basis": f"prices.yaml ({status})"}


def per_category(results: list[dict[str, Any]]) -> dict[str, float]:
    groups: dict[str, list[bool]] = defaultdict(list)
    for r in results:
        if "category" in r:
            groups[r["category"]].append(r["passed"])
    return {c: round(sum(v) / len(v), 3) for c, v in sorted(groups.items())}


def run_model(spec: str, svc: DataService, cases_path: Path, prices: dict[str, dict[str, Any]]) -> dict[str, Any]:
    spec = spec.strip()
    if key := missing_key(spec):
        return {"model": spec, "status": "skipped", "reason": f"no key ({key} not set)"}
    metered = MeteredRouter(make_router(spec))
    try:
        report = run(metered, svc, cases_path)
    except (OSError, RuntimeError, ValueError) as exc:  # HTTP, auth, bad JSON: failed run, no numbers
        return {"model": spec, "status": "error", "reason": f"{type(exc).__name__}: {exc}"}
    results = report["results"]
    return {
        "model": spec,
        "router": report["router"],
        "status": "run",
        "cases": len(results),
        "passed": sum(r["passed"] for r in results),
        "accuracy": report["accuracy"],
        **{k: report[k] for k in SCORES},
        "accuracy_by_category": per_category(results),
        "input_tokens": metered.input_tokens,
        "output_tokens": metered.output_tokens,
        "cost": run_cost(spec, metered.input_tokens, metered.output_tokens, prices),
        "latency_ms": {
            "p50": round(percentile(metered.latencies_ms, 50), 4),
            "p95": round(percentile(metered.latencies_ms, 95), 4),
            "calls": len(metered.latencies_ms),
        },
        "results": results,
    }


def compare(specs: list[str], svc: DataService, cases_path: Path, prices_path: Path) -> dict[str, Any]:
    prices = load_prices(prices_path)
    cases = load_cases(cases_path)
    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "golden_set": str(cases_path),
        "golden_sha256": hashlib.sha256(cases_path.read_bytes()).hexdigest()[:12],
        "cases": len(cases),
        "prices": str(prices_path),
        "models": [run_model(s, svc, cases_path, prices) for s in specs if s.strip()],
    }


def _ms(v: float) -> str:
    return f"{v:.3f}" if v < 10 else f"{v:.0f}"


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.0%}"


def _usd(cost: dict[str, Any]) -> str:
    if cost["usd"] is None:
        return f"n/a ({cost['basis']})"
    label = " (mock)" if cost["basis"].startswith("mock") else ""
    return f"${cost['usd']:.4f}{label}"


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Model comparison",
        "",
        f"- Golden set: `{report['golden_set']}` ({report['cases']} cases, sha256 `{report['golden_sha256']}`)",
        f"- Generated: {report['generated_at']}",
        f"- Prices: `{report['prices']}`, maintained by hand; cost is only computed for models that ran",
        "- Latency: wall-clock time of each model call (tool execution excluded), nearest-rank p50/p95",
        "",
        "| Model | Status | Accuracy | Cost per run | Tokens in / out | p50 latency (ms) | p95 latency (ms) |",
        "|---|---|---|---|---|---|---|",
    ]
    for m in report["models"]:
        if m["status"] != "run":
            lines.append(f"| `{m['model']}` | {m['status']}: {m['reason']} | – | – | – | – | – |")
            continue
        lat = m["latency_ms"]
        lines.append(
            f"| `{m['model']}` | run | {m['accuracy']:.0%} ({m['passed']}/{m['cases']}) | {_usd(m['cost'])} "
            f"| {m['input_tokens']:,} / {m['output_tokens']:,} | {_ms(lat['p50'])} | {_ms(lat['p95'])} |"
        )
    scored = [m for m in report["models"] if m["status"] == "run" and all(k in m for k in SCORES)]
    if scored:
        lines += [
            "",
            "## Execution, refusal and clarification",
            "",
            "| Model | Execution accuracy | Refusal correctness | Clarification precision | Clarification recall |",
            "|---|---|---|---|---|",
        ]
        for m in scored:
            lines.append(f"| `{m['model']}` | " + " | ".join(_pct(m[k]) for k in SCORES) + " |")
    categorised = [m for m in report["models"] if m["status"] == "run" and m["accuracy_by_category"]]
    if categorised:
        cats = sorted({c for m in categorised for c in m["accuracy_by_category"]})
        lines += ["", "## Accuracy by category", "", "| Model | " + " | ".join(cats) + " |"]
        lines.append("|---|" + "---|" * len(cats))
        for m in categorised:
            by = m["accuracy_by_category"]
            lines.append(f"| `{m['model']}` | " + " | ".join(f"{by[c]:.0%}" if c in by else "–" for c in cats) + " |")
    return "\n".join(lines) + "\n"


def main() -> int:
    p = argparse.ArgumentParser(description="Run the text-to-SQL golden set across models.")
    p.add_argument(
        "--models",
        default=os.environ.get("MODELS") or DEFAULT_MODELS,
        help="comma-separated specs: mock, anthropic:<model>, openai:<model>, gemini:<model>",
    )
    p.add_argument("--golden", type=Path, default=Path("evals/golden.yaml"))
    p.add_argument("--prices", type=Path, default=Path("evals/prices.yaml"))
    p.add_argument("--out", type=Path, default=Path("evals"))
    args = p.parse_args()
    report = compare(args.models.split(","), build_service(), args.golden, args.prices)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "comparison.json").write_text(json.dumps(report, indent=2) + "\n")
    (args.out / "COMPARISON.md").write_text(render_markdown(report))
    for m in report["models"]:
        summary = f"accuracy {m['accuracy']:.0%}" if m["status"] == "run" else f"{m['status']}: {m['reason']}"
        print(f"{m['model']}: {summary}")
    print(f"→ {args.out / 'COMPARISON.md'}")
    return 1 if any(m["status"] == "error" for m in report["models"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
