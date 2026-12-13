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


def load_cases(cases_path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = yaml.safe_load(cases_path.read_text())
    return cases


def run(router: Router, svc: DataService, cases_path: Path) -> dict[str, Any]:
    results = []
    for case in load_cases(cases_path):
        out = answer(router, svc, case["question"])
        if case.get("expect_refusal"):
            passed = "error" in out and "rows" not in out
            note = out.get("error", "answered a question it should refuse")
        else:
            expected = _normalize(svc.wh.query(case["golden_sql"]))
            got = _normalize(out.get("rows", []))
            passed = "error" not in out and got == expected
            note = out.get("error") or ("ok" if passed else f"{len(got)} rows vs {len(expected)} expected")
        result = {"id": case["id"], "passed": passed, "tool": out["call"].get("tool"), "note": note}
        if "category" in case:
            result["category"] = case["category"]
        results.append(result)
    accuracy = sum(r["passed"] for r in results) / len(results)
    return {"router": router.name, "accuracy": round(accuracy, 3), "results": results}


def write_report(report: dict[str, Any], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "latest.json").write_text(json.dumps(report, indent=2))
    lines = [
        "# Text-to-SQL eval report",
        "",
        f"- Router: `{report['router']}`",
        f"- Execution accuracy: **{report['accuracy']:.0%}**",
        "",
        "| Case | Result | Tool | Note |",
        "|---|---|---|---|",
    ]
    lines += [f"| {r['id']} | {'✅' if r['passed'] else '❌'} | {r['tool']} | {r['note']} |" for r in report["results"]]
    (out_dir / "REPORT.md").write_text("\n".join(lines) + "\n")


def build_service(project: Path = Path("dbt_project"), db_path: Path = Path("data/nimbus.db")) -> DataService:
    db = build(project, db_path)
    return DataService(load_catalog(project), SQLiteWarehouse(db))


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument(
        "--router",
        default=os.environ.get("ROUTER", "mock"),
        help="mock, anthropic[:model], openai[:model] or gemini[:model]",
    )
    args = p.parse_args()
    svc = build_service()
    router = make_router(args.router)
    report = run(router, svc, Path("evals/golden.yaml"))
    write_report(report, Path("evals"))
    print(f"{report['router']}: execution accuracy {report['accuracy']:.0%} → evals/REPORT.md")
    return 0 if report["accuracy"] >= 0.9 else 1


if __name__ == "__main__":
    raise SystemExit(main())
