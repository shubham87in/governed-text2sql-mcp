# Changelog

Changes merged to `main`, newest first. Dates are merge dates (UTC). Each entry links to its pull request; earlier work was committed directly before pull requests were used.

## Unreleased

- **Text-to-SQL eval and ambiguity guardrail** ([#3](https://github.com/shubham87in/governed-text2sql-mcp/pull/3), 2026-12-13): golden set grown from 10 to 36 questions in five categories (simple metric, join, time filter, should refuse, should clarify). New catalog-driven clarification check for ambiguous metric terms and missing time ranges, scored separately from execution accuracy.
- **Model-comparison runner** ([#2](https://github.com/shubham87in/governed-text2sql-mcp/pull/2), 2026-12-13): Anthropic, OpenAI and Gemini routers behind the existing `Router` interface (stdlib only), and a runner that reports accuracy, cost per run and p50/p95 latency per model.

## 0.2.0

- **Parser-based `run_sql` guard** ([#1](https://github.com/shubham87in/governed-text2sql-mcp/pull/1), 2026-12-10): the guard is rewritten on sqlglot with the same API. Writes and DDL are rejected anywhere in the tree (CTEs included), as are stacked statements, recursive CTEs, unexposed or schema-qualified tables, table/file/system functions and PII columns in any position. The row limit is always enforced.
- **Query-cost guardrails** (same PR): cartesian joins are rejected, and so are unfiltered queries on large fact tables unless a LIMIT applies. The reason is reported back to the client.

## Initial version (2026-12-08)

- Demo dbt project with governance metadata and semantic models (plus a MetricFlow time spine).
- Catalog loader, semantic compiler and a PII-aware SQL guard.
- MCP server, tool service and audit log.
- Execution-accuracy evals, tests, CI and README.
