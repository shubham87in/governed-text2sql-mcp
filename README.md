# Governed Text-to-SQL MCP

**An MCP server that lets AI agents answer data questions from your dbt project without ever seeing PII, private models, or making up a metric definition.**

Point Claude, Cursor, or any MCP client at it and ask *"Revenue by segment for EMEA"*. The agent doesn't write that SQL: it picks a certified metric, dimensions and filters, and the server compiles the query from the dbt semantic model. So the answer matches the dashboard. When no metric fits, a guarded read-only SQL escape hatch is available, and every call lands in an audit log.

## Why

Text-to-SQL demos fail in production for three reasons: the model invents its own definition of "revenue", it reads columns it shouldn't, and nobody can tell whether it got better or worse after a change. This server tackles each one:

| Problem | Answer here |
|---|---|
| Metric drift | `query_metrics` compiles SQL from dbt `semantic_models` and `metrics`. Filters like "completed orders only" live in YAML, not in a prompt |
| Data exposure | Only models with `access: public` and `meta.ai_enabled: true` are visible. Columns with `meta.pii: true` can't be selected, and `SELECT *` on PII tables is refused |
| Unsafe SQL | `run_sql` allows one SELECT on exposed models, caps rows, and runs on a read-only connection |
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
    S --> G[SQL guard<br/>SELECT-only · exposed models · no PII] --> W
    S --> A[(audit.jsonl)]
```

## Tools

| Tool | Purpose |
|---|---|
| `list_models` | Public, AI-enabled models with description and grain |
| `describe_model` | Columns, types, tests; PII columns flagged `queryable: false` |
| `list_metrics` | Certified metrics, groupable dimensions, time grains |
| `query_metrics` | Metrics × dimensions × filters × time grain, compiled from the semantic layer (joins resolved through entities) |
| `run_sql` | Guarded escape hatch for questions no metric covers |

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

## Evals

`evals/golden.yaml` has 10 questions. Seven have a **golden SQL query written by hand against the marts**, independently of the semantic compiler, so a pass means the agent chose the right metric *and* the compiler applied the definition correctly. Three must be refused: customer emails, card data from a private model, and a `DELETE`.

The bundled mock router is deliberately naive. It *tries* the forbidden queries so the guard is exercised, and the refusals come from the server. Score Claude on the same set:

```bash
ROUTER=anthropic ANTHROPIC_API_KEY=... make eval
```

Current report: [evals/REPORT.md](evals/REPORT.md) (mock router: 10/10).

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
  guard.py              SQL guard for the escape hatch
  service.py            tool implementations + audit log
  server.py             MCP server (mcp ≥ 2.0)
  agent.py, evals.py    one-step agent and execution-accuracy evals
```

## License

MIT
