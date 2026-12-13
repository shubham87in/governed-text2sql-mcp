"""Ambiguity guardrail: when to ask, when not to, how it reaches the client, and how it is scored."""

import asyncio
from pathlib import Path

import pytest

from text2sql_mcp import clarify
from text2sql_mcp.agent import MockRouter, answer
from text2sql_mcp.catalog import load_catalog
from text2sql_mcp.evals import FLOORS, below_floor, load_cases, run, score
from text2sql_mcp.server import create_server
from text2sql_mcp.service import DataService

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "dbt_project"
GOLDEN = ROOT / "evals/golden.yaml"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("clarify")
    return create_server(PROJECT, tmp / "nimbus.db", tmp / "audit.jsonl")


@pytest.fixture(scope="module")
def svc(server):
    return server[1]


@pytest.fixture(scope="module")
def metrics(svc):
    return svc.list_metrics()["metrics"]


def test_synonyms_come_from_the_dbt_catalog(metrics):
    cat = load_catalog(PROJECT)
    assert "sales" in cat.metrics["revenue"].synonyms
    by_name = {m["name"]: m for m in metrics}
    assert "licenses" in by_name["seats_sold"]["synonyms"]
    assert by_name["orders"]["time_dimension"] == "order_date"
    assert clarify.metric_terms(metrics)["sales"] == ["revenue", "orders"]


@pytest.mark.parametrize(
    "question, reason, candidates",
    [
        ("What were sales by region?", clarify.AMBIGUOUS_METRIC, ["revenue", "orders"]),
        ("Show volume by product", clarify.AMBIGUOUS_METRIC, ["orders", "seats_sold"]),
        ("Sales by product since 2026-06-01", clarify.AMBIGUOUS_METRIC, ["revenue", "orders"]),
        ("How is revenue trending?", clarify.MISSING_TIME_RANGE, ["revenue"]),
        ("Recent orders by segment", clarify.MISSING_TIME_RANGE, ["orders"]),
    ],
)
def test_asks_when_ambiguous(metrics, question, reason, candidates):
    ask = clarify.check(question, metrics)
    assert ask is not None
    assert reason in ask["reasons"]
    assert ask["candidates"] == candidates
    assert ask["source"] == "guardrail" and ask["message"].endswith("?")


def test_ambiguous_metric_and_missing_range_together(metrics):
    ask = clarify.check("Is volume growing?", metrics)
    assert ask is not None
    assert ask["reasons"] == [clarify.AMBIGUOUS_METRIC, clarify.MISSING_TIME_RANGE]


@pytest.mark.parametrize(
    "question",
    [
        "What is total revenue?",  # all-time total is well defined
        "Total sales revenue by product",  # "revenue" settles "sales"
        "Order volume by region",  # longest term wins: "order volume" is orders
        "Revenue and orders by region",  # two named metrics
        "Monthly revenue trend between 2026-01-01 and 2026-06-30",  # trend with a range
        "Revenue trend in 2026",
        "How did orders change last quarter?",
        "How many customers in each region?",  # no metric term: nothing to clarify
    ],
)
def test_does_not_ask_when_clear(metrics, question):
    assert clarify.check(question, metrics) is None


def test_query_metrics_returns_clarification_instead_of_rows(svc):
    out = svc.query_metrics(question="Sales by region", metrics=["revenue"], group_by=["region"])
    assert set(out) == {"clarification"}
    assert out["clarification"]["candidates"] == ["revenue", "orders"]
    assert "clarification" in svc.audit_log.read_text().splitlines()[-1]
    assert "rows" in svc.query_metrics(question="Revenue by region", metrics=["revenue"], group_by=["region"])
    assert "rows" in svc.query_metrics(metrics=["revenue"], group_by=["region"])  # no question: no check


def test_guardrail_can_be_switched_off(svc):
    off = DataService(svc.cat, svc.wh, clarify=False)
    assert off.clarification("What were sales by region?") is None
    assert "rows" in off.query_metrics(question="What were sales by region?", metrics=["revenue"])


def test_refusal_wins_over_clarification(svc):
    out = svc.run_sql("SELECT card_last4 FROM stg_payments", question="Card numbers for recent orders")
    assert "Rejected" in out["error"] and "clarification" not in out
    ok_sql = "SELECT SUM(amount_usd) FROM fct_orders WHERE status = 'completed'"
    assert "clarification" in svc.run_sql(ok_sql, question="What were sales?")


def test_router_can_ask_too(svc):
    out = answer(MockRouter(), DataService(svc.cat, svc.wh, clarify=False), "Show me the numbers for APAC")
    assert out["call"]["tool"] == "ask_clarification"
    assert out["clarification"]["source"] == "router"
    assert out["clarification"]["candidates"] == ["revenue", "orders", "seats_sold"]


def test_mcp_client_sees_clarification(server):
    mcp, _ = server
    args = {"metrics": ["revenue"], "group_by": ["region"], "question": "How are sales trending by region?"}
    result = asyncio.run(mcp.call_tool("query_metrics", args))
    assert not result.is_error
    assert "clarification" in str(result.content)


def test_golden_set_shape():
    cases = load_cases(GOLDEN)
    assert len(cases) >= 30
    assert len({c["id"] for c in cases}) == len(cases)
    counts = {cat: sum(c["category"] == cat for c in cases) for cat in {c["category"] for c in cases}}
    assert set(counts) == {"simple_metric", "join", "time_filter", "should_refuse", "should_clarify"}
    assert min(counts.values()) >= 5


def test_scoring_is_separate_per_expectation():
    results = [
        {"expect": "answer", "asked": False, "passed": True, "category": "a"},
        {"expect": "answer", "asked": True, "passed": False, "category": "a"},  # asked needlessly
        {"expect": "refuse", "asked": False, "passed": True, "category": "r"},
        {"expect": "clarify", "asked": True, "passed": True, "category": "c"},
        {"expect": "clarify", "asked": False, "passed": False, "category": "c"},  # missed
    ]
    s = score(results)
    assert s["execution_accuracy"] == 0.5
    assert s["refusal_accuracy"] == 1.0
    assert s["clarification_precision"] == 0.5  # 1 of 2 asks was warranted
    assert s["clarification_recall"] == 0.5  # 1 of 2 needed asks happened
    assert s["by_category"]["c"] == {"n": 2, "passed": 1, "accuracy": 0.5}
    assert below_floor(s)


def test_mock_meets_floors_and_guardrail_matters(svc):
    on = run(MockRouter(), svc, GOLDEN)
    assert on["accuracy"] == 1.0 and not below_floor(on)
    off = run(MockRouter(), DataService(svc.cat, svc.wh, clarify=False), GOLDEN)
    assert off["clarification_recall"] < FLOORS["clarification_recall"]
    assert off["execution_accuracy"] == on["execution_accuracy"]
