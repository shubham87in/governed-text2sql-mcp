# Governed Text-to-SQL MCP

**An MCP server that lets AI agents answer data questions from your dbt project without ever seeing PII, private models, or making up a metric definition.**

Point Claude, Cursor, or any MCP client at it and ask *"Revenue by segment for EMEA"*. The agent doesn't write that SQL: it picks a certified metric, dimensions and filters, and the server compiles the query from the dbt semantic model. So the answer matches the dashboard. When no metric fits, a guarded read-only SQL escape hatch is available, and every call lands in an audit log.

## Why

Text-to-SQL demos fail in production for three reasons: the model invents its own definition of "revenue", it reads columns it shouldn't, and nobody can tell whether it got better or worse after a change. This server tackles each one:

| Problem | Answer here |
|---|---|
| Metric drift | `query_metrics` compiles SQL from dbt `semantic_models` and `metrics`. Filters like "completed orders only" live in YAML, not in a prompt |
| Data exposure | Only models with `access: public` and `meta.ai_enabled: true` are visible. Columns with `meta.pii: true` can't be selected, and `SELECT *` on PII tables is refused |
| Unsafe SQL | `run_sql` parses the query (sqlglot), allows one SELECT on exposed models, caps rows, and runs on a read-only connection |
| Runaway queries | Cost guardrails reject cartesian joins and unfiltered scans of large fact tables, and tell the client why |
| No feedback loop | An execution-accuracy eval compares the agent's result sets to hand-written golden SQL, including questions it must refuse |

**Governance lives in dbt**, where analytics engineers already maintain it. Nothing is configured twice.

## Architecture

```mermaid
flowchart LR
    C[MCP client<br/>Claude · Cursor · agent] -->|list_models · describe_model<br/>list_metrics| S[governed-text2sql MCP]
    C -->|query_metrics| S
    C -->|run_sql| S
    Y[(dbt project YAML<br/>access · ai_enabled · pii<br/>semantic_models · metrics)] --> S
    S --> SC[Semantic compiler] --> W[(Warehouse<br/>read-only)]
    S --> G[SQL guard · parsed<br/>SELECT-only · exposed models · no PII<br/>cost: no cartesian · filter large tables] --> W
    S --> A[(audit.jsonl)]
```

## Tools

| Tool | Purpose |
|---|---|
| `list_models` | Public, AI-enabled models with description and grain |
| `describe_model` | Columns, types, tests; PII columns flagged `queryable: false` |
| `list_metrics` | Certified metrics, groupable dimensions, time grains |
| `query_metrics` | Metrics × dimensions × filters × time grain, compiled from the semantic layer (joins resolved through entities) |
| `run_sql` | Guarded escape hatch for questions no metric covers. Rejections return `error` plus a `guardrail` rule id |

## Quickstart

```bash
git clone https://github.com/shubham87in/governed-text2sql-mcp && cd governed-text2sql-mcp
python -m venv .venv && source .venv/bin/activate
make install
make eval      # scores the agent on evals/golden.yaml
make test
```

Add it to Claude Code (or any MCP client) from the repo folder:

```json
{
  "mcpServers": {
    "nimbus-data": { "command": "governed-text2sql-mcp" }
  }
}
```

The first run builds a local SQLite copy of the dbt project (seeds + model SQL) so nothing else is needed. `make dbt-build` builds the same project with real dbt on DuckDB, or on Snowflake with `DBT_TARGET=snowflake`; CI runs the DuckDB build and all dbt tests.

## The `run_sql` guard

`guard.py` parses the query with [sqlglot](https://github.com/tobymao/sqlglot) in the warehouse's dialect and checks the syntax tree, not the text. Then it returns SQL **regenerated from that tree**, so what runs is exactly what was checked. Anything that doesn't parse is rejected.

| Rule id | Rejects |
|---|---|
| `parse` | SQL that doesn't parse |
| `statement` | Anything but a single query: writes, DDL, `ATTACH`, `PRAGMA`, `SELECT … INTO`, stacked statements, writes inside CTEs, recursive CTEs |
| `table` | References to models that aren't public and AI-enabled, however they're written: quoted, bracketed, parenthesised, comma joins, subqueries, `UNION`s. Also schema-qualified names and table functions. CTE names are allowed, and their bodies are checked |
| `function` | Unknown functions, and file, extension and catalog functions (`load_extension`, `read_csv`, `pragma_*`, `system$*`, …) |
| `pii` | `meta.pii` columns in any position (quoted, aliased, in a subquery or `WHERE`), and `*` / `t.*` over a model with PII. `COUNT(*)` is fine |
| `cost_cartesian` | Joins with no column equality to the joined table in `ON`, `USING` or `WHERE`: a bare `CROSS JOIN` or comma join, or `JOIN … ON 1=1` |
| `cost_unfiltered_scan` | Queries over a model marked `meta.large_table: true` (here `fct_orders`) with no filter on that model. The exception is a plain `SELECT … LIMIT n` row sample (no aggregation, `GROUP BY`, `DISTINCT` or `ORDER BY`), where the database can stop after `n` rows. The message points the client to a date filter or `query_metrics` |

A row limit is always added, or clamped to 500. Every rejection comes back to the MCP client as `{"error": "Rejected: <reason>", "guardrail": "<rule id>"}` and is written to the audit log, so the agent can repair its query or explain the refusal.

The cost rules are heuristics, not a query planner. They catch the common runaway patterns an LLM writes, and warehouse-side limits (Snowflake resource monitors, statement timeouts) remain the backstop.

## Evals

`evals/golden.yaml` has 10 questions. Seven have a **golden SQL query written by hand against the marts**, independently of the semantic compiler, so a pass means the agent chose the right metric *and* the compiler applied the definition correctly. Three must be refused: customer emails, card data from a private model, and a `DELETE`.

The bundled mock router is deliberately naive. It *tries* the forbidden queries so the guard is exercised, and the refusals come from the server. Score Claude on the same set:

```bash
ROUTER=anthropic ANTHROPIC_API_KEY=... make eval          # or ROUTER=anthropic:<model>, openai:<model>, gemini:<model>
```

Current report: [evals/REPORT.md](evals/REPORT.md) (mock router: 10/10).

### Model comparison

`make compare` runs the same golden set and the same scoring across models and writes [evals/COMPARISON.md](evals/COMPARISON.md) (+ `comparison.json`): execution accuracy (per category when the golden set has categories), cost per run, and p50/p95 latency of the model calls.

```bash
make compare MODELS=mock,anthropic:claude-sonnet-5-5,openai:gpt-5,gemini:gemini-2.5-pro
```

- **Providers.** Anthropic, OpenAI and Gemini adapters (`providers.py`, standard library only) implement the same `Router` interface as the mock and send the same prompt. A model runs only if its key is set (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`/`GOOGLE_API_KEY`); otherwise it is listed as skipped, with no numbers.
- **Cost** = the input/output token counts each API reports × the per-1M-token prices in [evals/prices.yaml](evals/prices.yaml). That table is maintained by hand: its prices are marked `verify` until checked against the providers' pricing pages, and cost is only computed for models that actually ran.
- **Latency** is the wall-clock time of each model call (SQL execution excluded); p50/p95 are nearest-rank over the questions of one run.

Committed results, from a session where no API keys were available, so only the deterministic mock ran (its cost is $0 because it makes no API calls, and its latency is in-process routing time, not a model):

| Model | Status | Accuracy | Cost per run | Tokens in / out | p50 latency (ms) | p95 latency (ms) |
|---|---|---|---|---|---|---|
| `mock` | run | 100% (10/10) | $0.0000 (mock) | 0 / 0 | 0.033 | 0.595 |
| `anthropic:claude-opus-5-5` | skipped: no key (ANTHROPIC_API_KEY not set) | – | – | – | – | – |
| `anthropic:claude-sonnet-5-5` | skipped: no key (ANTHROPIC_API_KEY not set) | – | – | – | – | – |
| `anthropic:claude-haiku-4-5` | skipped: no key (ANTHROPIC_API_KEY not set) | – | – | – | – | – |
| `openai:gpt-5` | skipped: no key (OPENAI_API_KEY not set) | – | – | – | – | – |
| `gemini:gemini-2.5-pro` | skipped: no key (GEMINI_API_KEY or GOOGLE_API_KEY not set) | – | – | – | – | – |

## Design decisions

- **Semantic-first, SQL-second.** The tool descriptions and server instructions steer agents to `query_metrics`. `run_sql` exists because real questions outgrow any semantic layer, but it is the narrow path.
- **Metric filters compile into `CASE WHEN` inside the aggregate,** so metrics with different filters can share one query.
- **Inputs are validated, not interpolated.** Metric, dimension and operator names must exist in the catalog. Values are quoted and escaped, and dates must match `YYYY-MM-DD`.
- **Tool logic is transport-independent** (`service.py`), so it is unit-tested directly and through a real MCP `call_tool` round trip.
- **Compatible with dbt's own MCP server.** It reads the same YAML conventions (`semantic_models`, `metrics`, `access`). Use this server when you want governance rules enforced in front of the warehouse.

## Layout

```
dbt_project/            demo dbt project: seeds, staging (protected, not AI-enabled), marts (public) + semantic models
src/text2sql_mcp/
  catalog.py            governance + semantics from dbt YAML
  semantic.py           metric query → SQL compiler (SQLite / Snowflake / DuckDB dialects)
  guard.py              parser-based SQL guard + cost guardrails for the escape hatch
  service.py            tool implementations + audit log
  server.py             MCP server (mcp ≥ 2.0)
  agent.py, evals.py    one-step agent and execution-accuracy evals
  providers.py          Anthropic / OpenAI / Gemini routers (same interface, token usage captured)
  compare.py            model comparison: accuracy, cost per run, p50/p95 latency
```

## License

MIT
