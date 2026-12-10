"""Parser-based guard for run_sql: safety bypasses, cost guardrails, and benign queries."""

from pathlib import Path

import pytest

from text2sql_mcp.catalog import load_catalog
from text2sql_mcp.guard import MAX_ROWS, SQLRejected, check
from text2sql_mcp.service import DataService
from text2sql_mcp.warehouse import SQLiteWarehouse, build

PROJECT = Path(__file__).resolve().parents[1] / "dbt_project"
CAT = load_catalog(PROJECT)


@pytest.fixture(scope="module")
def svc(tmp_path_factory):
    db = build(PROJECT, tmp_path_factory.mktemp("g") / "nimbus.db")
    return DataService(CAT, SQLiteWarehouse(db))


def rejected(sql: str) -> SQLRejected:
    with pytest.raises(SQLRejected) as exc:
        check(sql, CAT)
    return exc.value


# Each of these got past the old regex guard (a regex sees text; the warehouse sees a syntax tree).
@pytest.mark.parametrize(
    "sql, rule",
    [
        ('SELECT order_id, card_last4 FROM "stg_payments"', "table"),
        ("SELECT order_id, card_last4 FROM [stg_payments]", "table"),
        ("SELECT order_id, card_last4 FROM `stg_payments`", "table|parse"),
        ("SELECT order_id, card_last4 FROM (stg_payments)", "table|parse"),
        ("SELECT o.order_id FROM fct_orders o, stg_payments p WHERE o.order_id = p.order_id", "table"),
        ("SELECT product FROM fct_orders WHERE 0 UNION SELECT card_last4 FROM [stg_payments]", "table"),
        ("SELECT region FROM dim_customers WHERE customer_id IN (SELECT order_id FROM stg_payments)", "table"),
        ("WITH fct_orders AS (SELECT * FROM stg_payments) SELECT * FROM fct_orders", "table"),
        ("SELECT name FROM pragma_table_info('stg_payments')", "table|parse"),
        ('SELECT "c".* FROM dim_customers AS "c"', "pii"),
        ('SELECT "EMAIL" FROM dim_customers', "pii"),
        ("SELECT x FROM (SELECT email AS x FROM dim_customers)", "pii"),
        ("WITH c AS (SELECT * FROM dim_customers) SELECT region FROM c", "pii"),
        ("SELECT region FROM dim_customers WHERE email LIKE '%@gmail.com'", "pii"),
        ("SELECT 1 AS \"it's\"; DELETE FROM fct_orders; SELECT 'ok'", "statement"),
        ("WITH \"a's\" AS (SELECT 1) DELETE FROM fct_orders; SELECT 'done'", "statement"),
        ("WITH d AS (DELETE FROM fct_orders RETURNING *) SELECT * FROM d", "statement|parse"),
        ("SELECT * INTO loot FROM fct_orders", "statement|parse"),
        ("ATTACH DATABASE ':memory:' AS loot", "statement|parse"),
        ("PRAGMA table_info(dim_customers)", "statement|parse"),
        ("SELECT load_extension('/tmp/x.so')", "function"),
        ("SELECT sqlite_version()", "function"),
        ("SELECT region FROM main.dim_customers UNION SELECT name FROM loot.dim_customers", "table"),
        ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT x FROM c", "statement"),
        ("SELECT (((", "parse"),
        ("", "parse"),
    ],
)
def test_parser_guard_blocks_regex_bypasses(sql, rule):
    # "x|parse": exotic syntax that sqlglot may reject at parse time, which also fails closed.
    assert rejected(sql).rule in rule.split("|")


@pytest.mark.parametrize(
    "sql, rule",
    [
        (
            "SELECT c.region, o.product FROM dim_customers c CROSS JOIN fct_orders o WHERE o.order_date >= '2026-06-01'",
            "cost_cartesian",
        ),
        ("SELECT c.region FROM dim_customers c, dim_customers d", "cost_cartesian"),
        ("SELECT c.region FROM dim_customers c JOIN dim_customers d ON 1 = 1", "cost_cartesian"),
        ("SELECT c.region FROM dim_customers c, fct_orders o WHERE o.order_date >= '2026-06-01'", "cost_cartesian"),
        ("SELECT product, SUM(amount_usd) FROM fct_orders GROUP BY product", "cost_unfiltered_scan"),
        ("SELECT * FROM fct_orders", "cost_unfiltered_scan"),
        ("SELECT * FROM fct_orders WHERE 1 = 1", "cost_unfiltered_scan"),
        ("SELECT product FROM fct_orders ORDER BY amount_usd DESC LIMIT 10", "cost_unfiltered_scan"),
        ("SELECT DISTINCT product FROM fct_orders LIMIT 10", "cost_unfiltered_scan"),
        ("SELECT COUNT(*) FROM fct_orders LIMIT 1", "cost_unfiltered_scan"),
        (
            (
                "SELECT c.region, COUNT(*) FROM fct_orders o JOIN dim_customers c ON o.customer_id = c.customer_id "
                "WHERE c.segment = 'smb' GROUP BY c.region"
            ),
            "cost_unfiltered_scan",
        ),
    ],
)
def test_cost_guardrails(sql, rule):
    err = rejected(sql)
    assert err.rule == rule
    assert str(err)  # a reason the client can show


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT region, COUNT(*) AS customers FROM dim_customers GROUP BY region",
        "SELECT segment, region FROM dim_customers",
        "SELECT order_id, product, amount_usd FROM fct_orders LIMIT 20",
        "SELECT product, SUM(amount_usd) AS revenue FROM fct_orders WHERE order_date >= '2026-06-01' GROUP BY product",
        "SELECT * FROM fct_orders WHERE status = 'refunded' AND order_date >= '2026-11-01'",
        (
            "SELECT c.region, COUNT(*) AS orders FROM fct_orders o JOIN dim_customers c ON o.customer_id = c.customer_id "
            "WHERE o.order_date >= '2026-06-01' GROUP BY c.region"
        ),
        (
            "SELECT c.segment, SUM(o.amount_usd) FROM fct_orders o, dim_customers c "
            "WHERE o.customer_id = c.customer_id AND o.status = 'completed' GROUP BY c.segment"
        ),
        "SELECT c.region FROM dim_customers c JOIN fct_orders o USING (customer_id) WHERE o.product = 'core'",
        (
            "WITH recent AS (SELECT customer_id, amount_usd FROM fct_orders WHERE order_date >= '2026-10-01') "
            "SELECT customer_id, SUM(amount_usd) FROM recent GROUP BY customer_id ORDER BY 2 DESC LIMIT 10"
        ),
        "SELECT COUNT(*) FROM dim_customers",
        "SELECT region FROM dim_customers WHERE segment LIKE '%--%' OR segment = 'a; b'",
    ],
)
def test_allows_and_regenerates_runnable_sql(sql, svc):
    out = svc.run_sql(sql)
    assert "error" not in out, out.get("error")


def test_limit_added_and_clamped():
    assert check("SELECT region FROM dim_customers", CAT).endswith(f"LIMIT {MAX_ROWS}")
    assert check("SELECT region FROM dim_customers LIMIT 5", CAT).endswith("LIMIT 5")
    assert check("SELECT region FROM dim_customers LIMIT 99999", CAT).endswith(f"LIMIT {MAX_ROWS}")
    assert f"LIMIT {MAX_ROWS}" in check("SELECT region FROM dim_customers LIMIT (SELECT 99999)", CAT)


def test_rejection_reason_and_rule_reach_the_client(svc):
    out = svc.run_sql("SELECT product, SUM(amount_usd) FROM fct_orders GROUP BY product")
    assert out["guardrail"] == "cost_unfiltered_scan"
    assert out["error"].startswith("Rejected: fct_orders is a large table")
    assert "query_metrics" in out["error"]
    out = svc.run_sql("SELECT c.region FROM dim_customers c CROSS JOIN fct_orders o")
    assert out["guardrail"] == "cost_cartesian"


def test_large_table_flag_comes_from_dbt_meta():
    assert CAT.models["fct_orders"].large is True
    assert CAT.models["dim_customers"].large is False
