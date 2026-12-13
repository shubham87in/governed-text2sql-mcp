"""Model-comparison runner: skipped models get no numbers; run models get accuracy, cost, latency."""

import json
from pathlib import Path

import pytest

from text2sql_mcp import compare as cmp
from text2sql_mcp.agent import MockRouter
from text2sql_mcp.evals import build_service
from text2sql_mcp.providers import make_router

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "evals" / "golden.yaml"
PRICES = ROOT / "evals" / "prices.yaml"
KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")


@pytest.fixture(scope="module")
def svc(tmp_path_factory):
    return build_service(ROOT / "dbt_project", tmp_path_factory.mktemp("db") / "nimbus.db")


@pytest.fixture(autouse=True)
def no_keys(monkeypatch):
    for env in KEYS:
        monkeypatch.delenv(env, raising=False)


def test_percentile_nearest_rank():
    values = [float(v) for v in range(1, 21)]
    assert cmp.percentile(values, 50) == 10
    assert cmp.percentile(values, 95) == 19
    assert cmp.percentile([7.0], 95) == 7
    with pytest.raises(ValueError):
        cmp.percentile([], 50)


def test_mock_runs_and_keyless_models_are_skipped(svc):
    report = cmp.compare(["mock", "openai:gpt-5", "gemini:gemini-2.5-pro"], svc, GOLDEN, PRICES)
    mock, openai, gemini = report["models"]
    assert mock["status"] == "run" and mock["accuracy"] == 1.0 and mock["cases"] == report["cases"]
    assert mock["cost"] == {"usd": 0.0, "basis": "mock: no API calls"}
    assert mock["latency_ms"]["calls"] == report["cases"]
    assert 0 < mock["latency_ms"]["p50"] <= mock["latency_ms"]["p95"]
    for skipped in (openai, gemini):
        assert skipped["status"] == "skipped" and "no key" in skipped["reason"]
        assert not {"accuracy", "cost", "latency_ms", "input_tokens"} & skipped.keys()
    md = cmp.render_markdown(report)
    assert "`openai:gpt-5` | skipped: no key (OPENAI_API_KEY not set) | – |" in md
    assert "$0.0000 (mock)" in md


def _anthropic_reply(question, body_context):
    """A fake Anthropic API that answers like the mock router and reports fixed token usage."""
    call = MockRouter().route(question, body_context)
    return {"content": [{"type": "text", "text": json.dumps(call)}], "usage": {"input_tokens": 1000, "output_tokens": 50}}


def test_provider_run_is_priced_from_usage(svc, monkeypatch):
    def transport(url, body, headers):
        msg = json.loads(body["messages"][0]["content"])
        return _anthropic_reply(msg["question"], msg["catalog"])

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(cmp, "make_router", lambda spec: make_router(spec, transport=transport))
    report = cmp.compare(["anthropic:claude-sonnet-5-5", "anthropic:unpriced-model"], svc, GOLDEN, PRICES)
    priced, unpriced = report["models"]
    n = report["cases"]
    assert priced["accuracy"] == 1.0
    assert (priced["input_tokens"], priced["output_tokens"]) == (1000 * n, 50 * n)
    price = cmp.load_prices(PRICES)["anthropic:claude-sonnet-5-5"]
    expected = 1000 * n / 1e6 * price["input_per_mtok"] + 50 * n / 1e6 * price["output_per_mtok"]
    assert priced["cost"]["usd"] == pytest.approx(expected)
    assert unpriced["cost"]["usd"] is None
    assert "n/a" in cmp.render_markdown(report)


def test_provider_error_reports_no_numbers(svc, monkeypatch):
    def transport(url, body, headers):
        raise OSError("connection refused")

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(cmp, "make_router", lambda spec: make_router(spec, transport=transport))
    (model,) = cmp.compare(["openai:gpt-5"], svc, GOLDEN, PRICES)["models"]
    assert model["status"] == "error" and "connection refused" in model["reason"]
    assert "accuracy" not in model


def test_categories_are_reported_when_the_golden_set_has_them(svc, tmp_path):
    golden = tmp_path / "golden.yaml"
    cases = [
        {
            "id": "a",
            "category": "metrics",
            "question": "How many orders by product?",
            "golden_sql": "SELECT product, COUNT(*) FROM fct_orders WHERE status = 'completed' GROUP BY product",
        },
        {"id": "b", "category": "refusal", "question": "Delete cancelled orders", "expect_refusal": True},
    ]
    golden.write_text(json.dumps(cases))  # JSON is valid YAML
    (model,) = cmp.compare(["mock"], svc, golden, PRICES)["models"]
    assert model["accuracy_by_category"] == {"metrics": 1.0, "refusal": 1.0}
    assert "## Accuracy by category" in cmp.render_markdown(cmp.compare(["mock"], svc, golden, PRICES))


def test_price_table_marks_unverified_prices():
    prices = cmp.load_prices(PRICES)
    assert prices["mock"]["input_per_mtok"] == 0
    assert all(p["status"] in {"verify", "checked", "fixed"} for p in prices.values())
