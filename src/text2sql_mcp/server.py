"""MCP server exposing governed dbt models and metrics to AI clients (Claude, Cursor, agents)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from .catalog import load_catalog
from .service import DataService
from .warehouse import SQLiteWarehouse, build

INSTRUCTIONS = """Answer data questions about Nimbus using governed dbt definitions.
1. Prefer `query_metrics`: it uses the certified metric definitions, so numbers match dashboards.
2. Call `list_metrics` to see metrics and dimensions, `describe_model` for column details.
3. Use `run_sql` only when no metric fits. It is read-only, limited to public models, and
   PII columns are blocked. Never try to work around a rejection; explain it to the user.
4. Pass the user's question verbatim as `question`. If it is ambiguous (a term that means several
   metrics, or a trend with no time range) the result is `{"clarification": {...}}` instead of rows:
   ask the user that question, then call again with their answer."""


def create_server(
    project_dir: Path, db_path: Path, audit_log: Path | None = None, clarify: bool = True
) -> tuple[MCPServer, DataService]:
    if not db_path.exists():
        build(project_dir, db_path)
    svc = DataService(load_catalog(project_dir), SQLiteWarehouse(db_path), audit_log, clarify=clarify)
    mcp = MCPServer("governed-text2sql", instructions=INSTRUCTIONS)

    @mcp.tool()
    def list_models() -> list[dict[str, Any]]:
        """List dbt models that are public and enabled for AI, with descriptions and grain."""
        return svc.list_models()

    @mcp.tool()
    def describe_model(name: str) -> dict[str, Any]:
        """Columns, types, descriptions and tests for one exposed model. PII columns are marked not queryable."""
        return svc.describe_model(name)

    @mcp.tool()
    def list_metrics() -> dict[str, Any]:
        """Certified metrics, the dimensions they can be grouped or filtered by, and time grains."""
        return svc.list_metrics()

    @mcp.tool()
    def query_metrics(
        metrics: list[str],
        group_by: list[str] | None = None,
        time_grain: str | None = None,
        filters: list[dict[str, Any]] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        order_by: str | None = None,
        limit: int = 100,
        question: str | None = None,
    ) -> dict[str, Any]:
        """Query certified metrics. filters: [{"dimension": "region", "op": "=", "value": "EMEA"}].
        Dates are YYYY-MM-DD. time_grain is day, month or year. Returns the compiled SQL and rows.
        question: the user's words; if ambiguous, returns {"clarification": ...} to ask the user instead."""
        return svc.query_metrics(
            question=question,
            metrics=metrics,
            group_by=group_by or [],
            time_grain=time_grain,
            filters=filters or [],
            start_date=start_date,
            end_date=end_date,
            order_by=order_by,
            limit=limit,
        )

    @mcp.tool()
    def run_sql(sql: str, question: str | None = None) -> dict[str, Any]:
        """Run one read-only SELECT against exposed models when no metric fits. PII columns are blocked.
        question: the user's words; if ambiguous, returns {"clarification": ...} to ask the user instead."""
        return svc.run_sql(sql, question=question)

    return mcp, svc


def main() -> None:
    root = Path(os.environ.get("DBT_PROJECT_DIR", "dbt_project"))
    clarify = os.environ.get("TEXT2SQL_CLARIFY", "1").lower() not in {"0", "false", "off", "no"}
    db = Path(os.environ.get("NIMBUS_DB", "data/nimbus.db"))
    mcp, _ = create_server(root, db, Path("data/audit.jsonl"), clarify=clarify)
    if os.environ.get("MCP_TRANSPORT") == "http":
        mcp.run("streamable-http", port=int(os.environ.get("PORT", "8000")))
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()
