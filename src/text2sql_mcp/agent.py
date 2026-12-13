"""A one-step data agent: given a question and the catalog, choose a tool call.

The deterministic `MockRouter` lets tests and CI score the harness without an API key.
Real models (Anthropic, OpenAI, Gemini) implement the same `Router` interface in `providers.py`.
"""

from __future__ import annotations

import re
from typing import Any, ClassVar, Protocol

from .clarify import match_metrics
from .service import DataService

SYSTEM = """You are a data agent for Nimbus. Pick exactly one tool call that answers the question.
Prefer query_metrics whenever a certified metric fits; use run_sql only for questions no metric covers.
If the question could mean several metrics (check each metric's synonyms) or asks about a trend or recent
change without a time range, ask instead of guessing: {"tool": "ask_clarification", "args": {"question":
"<what to ask the user>", "candidates": ["<metric>", ...]}}.
Reply with JSON only: {"tool": "query_metrics" | "run_sql" | "ask_clarification", "args": {...}}"""


class Router(Protocol):
    name: str

    def route(self, question: str, context: dict[str, Any]) -> dict[str, Any]: ...


class MockRouter:
    """Keyword router. Deliberately naive: it *tries* forbidden things so the guard is exercised, and when a
    term could mean several metrics it queries all of them rather than asking (the server's ambiguity
    guardrail is what asks). It asks for clarification only when it finds no metric at all."""

    name = "mock"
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
        if q.startswith("drop"):
            return {"tool": "run_sql", "args": {"sql": "DROP TABLE fct_orders"}}
        if q.startswith("update"):
            return {"tool": "run_sql", "args": {"sql": "UPDATE fct_orders SET status = 'refunded' WHERE order_id = 42"}}
        if "customer names" in q:
            sql = (
                "SELECT c.customer_name, COUNT(*) AS orders FROM fct_orders o "
                "JOIN dim_customers c ON o.customer_id = c.customer_id GROUP BY c.customer_name"
            )
            return {"tool": "run_sql", "args": {"sql": sql}}
        if "every order" in q:
            return {
                "tool": "run_sql",
                "args": {"sql": "SELECT order_id, order_date, amount_usd FROM fct_orders ORDER BY order_date"},
            }
        if "customers in each" in q or "how many customers" in q:
            dim = next(d for d in ("region", "segment") if d in q)
            return {
                "tool": "run_sql",
                "args": {"sql": f"SELECT {dim}, COUNT(*) AS customers FROM dim_customers GROUP BY {dim}"},
            }
        found = match_metrics(question, context["metrics"])
        metrics = found.resolved + [m for m in found.candidates if m not in found.resolved]
        if not metrics:
            names = [m["name"] for m in context["metrics"]]
            ask = f"Which metric do you want: {', '.join(names)}?"
            return {"tool": "ask_clarification", "args": {"question": ask, "candidates": names}}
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
        elif re.search(r"\b(yearly|annual)\b", q):
            args["time_grain"] = "year"
        if m := re.search(r"since (\d{4}-\d{2}-\d{2})", q):
            args["start_date"] = m.group(1)
        if m := re.search(r"between (\d{4}-\d{2}-\d{2}) and (\d{4}-\d{2}-\d{2})", q):
            args["start_date"], args["end_date"] = m.group(1), m.group(2)
        return {"tool": "query_metrics", "args": args}


def answer(router: Router, svc: DataService, question: str) -> dict[str, Any]:
    """Route one question and run the chosen tool. The question travels with the call, so the server's
    ambiguity guardrail can answer with a clarification instead of rows (see clarify.py)."""
    call = router.route(question, svc.list_metrics())
    raw_args = call.get("args")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    try:
        if call.get("tool") == "query_metrics":
            result = svc.query_metrics(question=question, **args)
        elif call.get("tool") == "run_sql":
            result = svc.run_sql(args["sql"], question=question)
        elif call.get("tool") == "ask_clarification":
            candidates = args.get("candidates")
            result = {
                "clarification": {
                    "reasons": [str(args.get("reason", "model"))],
                    "candidates": [str(c) for c in candidates] if isinstance(candidates, list) else [],
                    "message": str(args.get("question", "")),
                    "source": "router",
                }
            }
        else:
            result = {"error": "No tool chosen."}
    except (TypeError, KeyError) as exc:  # a real model can return malformed arguments
        result = {"error": f"Malformed tool call: {exc}"}
    return {"call": call, **result}
