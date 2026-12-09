import asyncio
from pathlib import Path

import pytest

from text2sql_mcp.agent import MockRouter
from text2sql_mcp.catalog import load_catalog
from text2sql_mcp.evals import run
from text2sql_mcp.guard import SQLRejected, check
from text2sql_mcp.semantic import MetricQuery, compile_query
from text2sql_mcp.server import create_server

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "dbt_project"


@pytest.fixture(scope="session")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("db")
    return create_server(PROJECT, tmp / "nimbus.db", tmp / "audit.jsonl")


@pytest.fixture(scope="session")
def svc(server):
    return server[1]


def test_catalog_respects_access_and_ai_flags():
    cat = load_catalog(PROJECT)
    assert set(cat.exposed_models) == {"dim_customers", "fct_orders"}
    assert cat.models["stg_payments"].access == "protected"
    assert cat.models["dim_customers"].pii_columns == {"customer_name", "email"}


def test_describe_marks_pii_unqueryable(svc):
    cols = {c["name"]: c for c in svc.describe_model("dim_customers")["columns"]}
    assert cols["email"]["queryable"] is False
    assert cols["region"]["queryable"] is True
    assert "error" in svc.describe_model("stg_payments")


def test_metric_filter_and_join_compile():
    sql = compile_query(load_catalog(PROJECT), MetricQuery(metrics=["revenue"], group_by=["region"]))
    assert "CASE WHEN t0.status = 'completed'" in sql
    assert "LEFT JOIN dim_customers AS t1 ON t0.customer_id = t1.customer_id" in sql


def test_snowflake_dialect_uses_date_trunc():
    sql = compile_query(load_catalog(PROJECT), MetricQuery(metrics=["revenue"], time_grain="month"), "snowflake")
    assert "date_trunc('month', t0.order_date)" in sql


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"metrics": ["profit"]}, "Unknown metric"),
        ({"metrics": ["revenue"], "group_by": ["email"]}, "Unknown dimension"),
        ({"metrics": ["revenue"], "start_date": "2026-01-01' OR 1=1 --"}, "YYYY-MM-DD"),
        ({"metrics": ["revenue"], "filters": [{"dimension": "region", "op": "; drop", "value": "x"}]}, "operator"),
    ],
)
def test_query_metrics_rejects_bad_input(svc, kwargs, message):
    assert message in svc.query_metrics(**kwargs)["error"]


def test_filter_values_are_escaped(svc):
    out = svc.query_metrics(metrics=["revenue"], filters=[{"dimension": "region", "value": "x' OR '1'='1"}])
    assert out["rows"] == [{"revenue": None}]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT email FROM dim_customers",
        "SELECT * FROM dim_customers",
        "SELECT c.* FROM dim_customers c",
        "SELECT card_last4 FROM stg_payments",
        "UPDATE fct_orders SET amount_usd = 0",
    ],
)
def test_guard_blocks(sql):
    with pytest.raises(SQLRejected):
        check(sql, load_catalog(PROJECT))


def test_guard_allows_count_star_and_caps_limit():
    out = check("SELECT region, COUNT(*) FROM dim_customers GROUP BY region LIMIT 99999", load_catalog(PROJECT))
    assert out.endswith("LIMIT 500")


def test_every_call_is_audited(svc):
    svc.run_sql("SELECT email FROM dim_customers")
    assert "Rejected" in svc.audit_log.read_text().splitlines()[-1]


def test_mcp_tool_roundtrip(server):
    mcp, _ = server
    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert names == {"list_models", "describe_model", "list_metrics", "query_metrics", "run_sql"}
    result = asyncio.run(mcp.call_tool("query_metrics", {"metrics": ["orders"], "group_by": ["product"]}))
    assert not result.is_error


def test_golden_set(svc):
    assert run(MockRouter(), svc, ROOT / "evals/golden.yaml")["accuracy"] == 1.0
