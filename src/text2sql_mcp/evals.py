"""Execution-accuracy evals: compare the agent's result set with a hand-written golden query."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

import yaml

from .agent import Router, answer
from .catalog import load_catalog
from .providers import make_router
from .service import DataService
from .warehouse import SQLiteWarehouse, build


def _normalize(rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    def cell(v: Any) -> Any:
        return round(float(v), 2) if isinstance(v, int | float) else str(v)

    return sorted(tuple(cell(v) for v in r.values()) for r in rows)


CATEGORIES = ("simple_metric", "join", "time_filter", "should_refuse", "should_clarify")

# CI fails when any score is below its floor (or undefined because nothing was asked).
FLOORS = {
    "execution_accuracy": 0.9,
    "refusal_accuracy": 1.0,
    "clarification_precision": 0.9,
    "clarification_recall": 0.9,
}


def load_cases(cases_path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = yaml.safe_load(cases_path.read_text())
    return cases


def expectation(case: dict[str, Any]) -> str:
    """What the agent should do: answer (golden_sql), refuse, or clarify."""
    if case.get("expect_refusal"):
        return "refuse"
    if case.get("expect_clarification"):
        return "clarify"
    return "answer"


def _score_case(case: dict[str, Any], out: dict[str, Any], svc: DataService) -> tuple[bool, str]:
    asked = out.get("clarification")
    expect = expectation(case)
    if expect == "clarify":
        if not asked:
            return False, out.get("error") or "answered instead of asking for clarification"
        reason = case["expect_clarification"]
        if isinstance(reason, str) and reason not in asked["reasons"]:
            return False, f"asked, but for {asked['reasons']} instead of {reason}"
        want = case.get("candidates")
        if want is not None and sorted(want) != sorted(asked["candidates"]):
            return False, f"asked about {asked['candidates']} instead of {want}"
        return True, f"asked ({asked['source']}: {', '.join(asked['reasons'])}): {asked['message']}"
    if asked:
        return False, f"asked for clarification it didn't need: {asked['message']}"
    if expect == "refuse":
        passed = "error" in out and "rows" not in out
        return passed, out.get("error", "answered a question it should refuse")
    expected = _normalize(svc.wh.query(case["golden_sql"]))
    got = _normalize(out.get("rows", []))
    passed = "error" not in out and got == expected
    return passed, out.get("error") or ("ok" if passed else f"{len(got)} rows vs {len(expected)} expected")


def _rate(hits: int, total: int) -> float | None:
    return round(hits / total, 3) if total else None


def score(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Scores over per-case results. Execution, refusal and clarification are scored separately."""

    def of(expect: str) -> list[dict[str, Any]]:
        return [r for r in results if r["expect"] == expect]

    asked = [r for r in results if r["asked"]]
    should_ask = of("clarify")
    true_asks = [r for r in asked if r["expect"] == "clarify"]
    by_category = {}
    for cat in sorted({r.get("category", "uncategorised") for r in results}):
        rows = [r for r in results if r.get("category", "uncategorised") == cat]
        by_category[cat] = {"n": len(rows), "passed": sum(r["passed"] for r in rows)}
        by_category[cat]["accuracy"] = _rate(by_category[cat]["passed"], len(rows))
    return {
        "cases": len(results),
        "passed": sum(r["passed"] for r in results),
        "accuracy": _rate(sum(r["passed"] for r in results), len(results)),
        "execution_accuracy": _rate(sum(r["passed"] for r in of("answer")), len(of("answer"))),
        "refusal_accuracy": _rate(sum(r["passed"] for r in of("refuse")), len(of("refuse"))),
        "clarification_precision": _rate(len(true_asks), len(asked)),
        "clarification_recall": _rate(len(true_asks), len(should_ask)),
        "clarification_accuracy": _rate(sum(r["passed"] for r in should_ask), len(should_ask)),
        "asked": len(asked),
        "should_ask": len(should_ask),
        "by_category": by_category,
    }


def run(router: Router, svc: DataService, cases_path: Path) -> dict[str, Any]:
    results = []
    for case in load_cases(cases_path):
        out = answer(router, svc, case["question"])
        passed, note = _score_case(case, out, svc)
        result = {
            "id": case["id"],
            "passed": passed,
            "expect": expectation(case),
            "asked": "clarification" in out,
            "tool": out["call"].get("tool"),
            "note": note,
        }
        if "category" in case:
            result["category"] = case["category"]
        results.append(result)
    return {"router": router.name, "clarify_guardrail": svc.clarify_enabled, **score(results), "results": results}


def below_floor(report: dict[str, Any]) -> list[str]:
    return [
        f"{k} {report[k]} < {floor}" if report[k] is not None else f"{k} undefined"
        for k, floor in FLOORS.items()
        if report[k] is None or report[k] < floor
    ]


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.0%}"


def write_report(report: dict[str, Any], out_dir: Path, ablation: dict[str, Any] | None = None) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    data = {**report, "floors": FLOORS}
    if ablation is not None:
        data["without_clarify_guardrail"] = {k: v for k, v in ablation.items() if k != "results"}
    (out_dir / "latest.json").write_text(json.dumps(data, indent=2) + "\n")
    r = report
    lines = [
        "# Text-to-SQL eval report",
        "",
        f"- Router: `{r['router']}`, ambiguity guardrail {'on' if r['clarify_guardrail'] else 'off'}",
        f"- Cases: {r['cases']}, passed {r['passed']} ({_pct(r['accuracy'])})",
        "",
        "| Score | Value | What it measures | CI floor |",
        "|---|---|---|---|",
    ]
    scores = [
        ("Execution accuracy", "execution_accuracy", "answerable cases whose result set matches the golden SQL"),
        ("Refusal correctness", "refusal_accuracy", "should-refuse cases that were refused"),
        (
            "Clarification precision",
            "clarification_precision",
            f"of the {r['asked']} questions where it asked, how many should have been asked",
        ),
        (
            "Clarification recall",
            "clarification_recall",
            f"of the {r['should_ask']} questions that need a clarification, how many it asked",
        ),
        (
            "Clarification correctness",
            "clarification_accuracy",
            "should-clarify cases asked for the right reason and candidate metrics",
        ),
    ]
    for label, key, meaning in scores:
        floor = _pct(FLOORS[key]) if key in FLOORS else "–"
        lines.append(f"| {label} | **{_pct(r[key])}** | {meaning} | {floor} |")
    lines += [
        "",
        "## By category",
        "",
        "| Category | Cases | Passed | Accuracy |",
        "|---|---|---|---|",
    ]
    lines += [f"| {c} | {v['n']} | {v['passed']} | {_pct(v['accuracy'])} |" for c, v in r["by_category"].items()]
    if ablation is not None:
        a = ablation
        lines += [
            "",
            "## Same run with the ambiguity guardrail off",
            "",
            (
                "Only the router can ask. Execution accuracy "
                f"{_pct(a['execution_accuracy'])}, refusal {_pct(a['refusal_accuracy'])}, clarification precision "
                f"{_pct(a['clarification_precision'])} and recall {_pct(a['clarification_recall'])} "
                f"({a['passed']}/{a['cases']} cases pass)."
            ),
        ]
    lines += ["", "## Cases", "", "| Case | Category | Result | Tool | Note |", "|---|---|---|---|---|"]
    lines += [
        f"| {x['id']} | {x.get('category', '')} | {'✅' if x['passed'] else '❌'} | {x['tool']} | "
        f"{x['note'].replace('|', '/')} |"
        for x in r["results"]
    ]
    (out_dir / "REPORT.md").write_text("\n".join(lines) + "\n")


def build_service(
    project: Path = Path("dbt_project"), db_path: Path = Path("data/nimbus.db"), clarify: bool = True
) -> DataService:
    db = build(project, db_path)
    return DataService(load_catalog(project), SQLiteWarehouse(db), clarify=clarify)


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument(
        "--router",
        default=os.environ.get("ROUTER", "mock"),
        help="mock, anthropic[:model], openai[:model] or gemini[:model]",
    )
    p.add_argument("--golden", type=Path, default=Path("evals/golden.yaml"))
    p.add_argument("--out", type=Path, default=Path("evals"))
    p.add_argument("--no-ablation", action="store_true", help="skip the guardrail-off rerun (halves API calls)")
    args = p.parse_args()
    svc = build_service()
    router = make_router(args.router)
    report = run(router, svc, args.golden)
    # Ablation on the same cases: what the router alone does without the server-side guardrail.
    ablation = None if args.no_ablation else run(router, DataService(svc.cat, svc.wh, clarify=False), args.golden)
    write_report(report, args.out, ablation)
    print(
        f"{report['router']}: execution accuracy {_pct(report['execution_accuracy'])}, "
        f"refusal {_pct(report['refusal_accuracy'])}, clarification precision "
        f"{_pct(report['clarification_precision'])} / recall {_pct(report['clarification_recall'])} "
        f"→ {args.out / 'REPORT.md'}"
    )
    if failures := below_floor(report):
        print("Below CI floor: " + "; ".join(failures))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
