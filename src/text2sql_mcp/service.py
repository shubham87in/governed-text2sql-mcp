"""Tool implementations, independent of the MCP transport so they are easy to test."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from . import guard
from .catalog import Catalog
from .semantic import MetricQuery, compile_query


class Warehouse(Protocol):
    dialect: str

    def query(self, sql: str) -> list[dict[str, Any]]: ...


class DataService:
    def __init__(self, catalog: Catalog, warehouse: Warehouse, audit_log: Path | None = None) -> None:
        self.cat = catalog
        self.wh = warehouse
        self.audit_log = audit_log

    # --- discovery --------------------------------------------------------------------------

    def list_models(self) -> list[dict[str, Any]]:
        return [
            {"name": m.name, "description": m.description, "grain": m.grain} for m in self.cat.exposed_models.values()
        ]

    def describe_model(self, name: str) -> dict[str, Any]:
        model = self.cat.exposed_models.get(name)
        if model is None:
            return {"error": f"Model {name!r} is not exposed to AI clients."}
        return {
            "name": model.name,
            "description": model.description,
            "grain": model.grain,
            "columns": [
                {
                    "name": c.name,
                    "type": c.data_type,
                    "description": c.description,
                    "tests": list(c.tests),
                    "queryable": not c.pii,
                }
                for c in model.columns.values()
            ],
        }

    def list_metrics(self) -> dict[str, Any]:
        return {
            "metrics": [
                {"name": m.name, "label": m.label, "description": m.description} for m in self.cat.metrics.values()
            ],
            "dimensions": self.cat.dimensions(),
            "time_grains": ["day", "month", "year"],
        }

    # --- querying ---------------------------------------------------------------------------

    def query_metrics(self, **kwargs: Any) -> dict[str, Any]:
        """Governed path: compile from the semantic layer, then execute."""
        try:
            sql = compile_query(self.cat, MetricQuery(**kwargs), self.wh.dialect)
        except (ValueError, KeyError) as exc:
            return self._audit("query_metrics", kwargs, error=str(exc))
        return self._execute("query_metrics", kwargs, sql)

    def run_sql(self, sql: str) -> dict[str, Any]:
        """Escape hatch for questions the semantic layer can't express. Guarded and audited."""
        try:
            safe = guard.check(sql, self.cat, self.wh.dialect)
        except guard.SQLRejected as exc:
            return self._audit("run_sql", {"sql": sql}, error=f"Rejected: {exc}", guardrail=exc.rule)
        return self._execute("run_sql", {"sql": sql}, safe)

    def _execute(self, tool: str, args: dict[str, Any], sql: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            rows = self.wh.query(sql)
        except Exception as exc:  # noqa: BLE001 - surface warehouse errors to the client so it can repair
            return self._audit(tool, args, sql=sql, error=f"Warehouse error: {exc}")
        ms = round((time.perf_counter() - t0) * 1000, 1)
        return self._audit(tool, args, sql=sql, rows=rows, ms=ms)

    def _audit(self, tool: str, args: dict[str, Any], **result: Any) -> dict[str, Any]:
        if self.audit_log:
            entry = {
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "tool": tool,
                "args": args,
                "sql": result.get("sql"),
                "rows": len(result.get("rows", [])),
                "error": result.get("error"),
                "guardrail": result.get("guardrail"),
            }
            self.audit_log.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_log.open("a") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")
        return result
