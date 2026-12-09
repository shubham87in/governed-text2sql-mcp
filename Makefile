.PHONY: install serve eval test lint dbt-build

install:
	pip install -e ".[dev]"

serve:
	governed-text2sql-mcp

eval:
	text2sql-eval

test:
	pytest -q

lint:
	ruff check src tests scripts
	mypy src --ignore-missing-imports

# Optional: build the same project with real dbt (DuckDB by default, or DBT_TARGET=snowflake)
dbt-build:
	pip install -e ".[dbt]"
	cd dbt_project && dbt seed --profiles-dir . --target $${DBT_TARGET:-duckdb} && dbt build --profiles-dir . --target $${DBT_TARGET:-duckdb}
