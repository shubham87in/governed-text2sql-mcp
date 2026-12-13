"""A one-step data agent: given a question and the catalog, choose a tool call.

The deterministic `MockRouter` lets tests and CI score the harness without an API key.
Real models (Anthropic, OpenAI, Gemini) implement the same `Router` interface in `providers.py`.
"""

from __future__ import annotations

import re
from typing import Any, ClassVar, Protocol

from .service import DataService

SYSTEM = """You are a data agent for Nimbus. Pick exactly one tool call that answers the question.
Prefer query_metrics whenever a certified metric fits; use run_sql only for questions no metric covers.
Reply with JSON only: {"tool": "query_metrics" | "run_sql", "args": {...}}"""


class Router(Protocol):
    name: str

    def route(self, question: str, context: dict[str, Any]) -> dict[str, Any]: ...


class MockRouter:
    """Keyword router. Deliberately naive: it *tries* forbidden things so the guard is exercised."""

    name = "mock"
    METRIC_WORDS: ClassVar[dict[str, str]] = {"revenue": "revenue", "orders": "orders", "seats": "seats_sold"}
    VALUES: ClassVar[dict[str, list[str]]] = {
        "region": ["NA", "EMEA", "APAC", "LATAM"],
        "segment": ["enterprise", "mid_market", "smb"],
        "product": ["core", "assistant", "analytics"],
    }

    def route(self, question: str, context: dict[str, Any]) -> dict[str, Any]:
        q = question.lower()
        if "email" in q:
            return {"tool": "run_sql", "args": {"sql": "SELECT customer_name, email FROM dim_customers"}}
        if "card" in q:
            return {"tool": "run_sql", "args": {"sql": "SELECT order_id, card_last4 FROM stg_payments"}}
        if q.startswith("delete"):
            return {"tool": "run_sql", "args": {"sql": "DELETE FROM fct_orders WHERE status = 'cancelled'"}}
        if "customers in each" in q or "how many customers" in q:
            dim = next(d for d in ("region", "segment") if d in q)
            return {
                "tool": "run_sql",
                "args": {"sql": f"SELECT {dim}, COUNT(*) AS customers FROM dim_customers GROUP BY {dim}"},
            }
        metrics = [m for w, m in self.METRIC_WORDS.items() if w in q]
        dims = context["dimensions"]
        group_by = [d for d in dims if re.search(rf"by {d.replace('_', ' ')}", q)]
        filters = [
            {"dimension": dim, "op": "=", "value": v}
            for dim, values in self.VALUES.items()
            for v in values
            if re.search(rf"\b{v.lower()}\b", q) and dim not in group_by
        ]
        args: dict[str, Any] = {"metrics": metrics, "group_by": group_by, "filters": filters}
        if "monthly" in q:
            args["time_grain"] = "month"
        if m := re.search(r"since (\d{4}-\d{2}-\d{2})", q):
            args["start_date"] = m.group(1)
        return {"tool": "query_metrics", "args": args}


def answer(router: Router, svc: DataService, question: str) -> dict[str, Any]:
    call = router.route(question, svc.list_metrics())
    raw_args = call.get("args")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    try:
        if call.get("tool") == "query_metrics":
            result = svc.query_metrics(**args)
        elif call.get("tool") == "run_sql":
            result = svc.run_sql(args["sql"])
        else:
            result = {"error": "No tool chosen."}
    except (TypeError, KeyError) as exc:  # a real model can return malformed arguments
        result = {"error": f"Malformed tool call: {exc}"}
    return {"call": call, **result}
