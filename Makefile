.PHONY: install serve eval compare test lint dbt-build

install:
	pip install -e ".[dev]"

serve:
	governed-text2sql-mcp

eval:
	text2sql-eval

# Same golden set across models. Models whose API key isn't set are listed as skipped, with no numbers.
# e.g. make compare MODELS=mock,anthropic:claude-sonnet-5-5,openai:gpt-5,gemini:gemini-2.5-pro
compare:
	text2sql-compare $(if $(MODELS),--models $(MODELS),)

test:
	pytest -q

lint:
	ruff check src tests scripts
	mypy src --ignore-missing-imports

# Optional: build the same project with real dbt (DuckDB by default, or DBT_TARGET=snowflake)
dbt-build:
	pip install -e ".[dbt]"
	cd dbt_project && dbt seed --profiles-dir . --target $${DBT_TARGET:-duckdb} && dbt build --profiles-dir . --target $${DBT_TARGET:-duckdb}
