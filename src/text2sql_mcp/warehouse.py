"""Build a local SQLite copy of the dbt project so the server runs with zero setup.

Seeds are loaded and each model's SQL is executed in dependency order, with `ref()` resolved
to table names. In production you point the server at the Snowflake schema dbt built instead.
"""

from __future__ import annotations

import csv
import re
import sqlite3
from pathlib import Path
from typing import Any

MODEL_ORDER = ["staging/stg_payments", "marts/dim_customers", "marts/fct_orders"]


def _typed(v: str) -> Any:
    for cast in (int, float):
        try:
            return cast(v)
        except ValueError:
            pass
    return v


def _render(sql: str) -> str:
    sql = re.sub(r"\{\{\s*ref\(['\"](\w+)['\"]\)\s*\}\}", r"\1", sql)
    return re.sub(r"cast\((.+?) as date\)", r"date(\1)", sql, flags=re.IGNORECASE)


def build(project_dir: Path, db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.unlink(missing_ok=True)
    con = sqlite3.connect(db_path)
    for seed in sorted((project_dir / "seeds").glob("*.csv")):
        with open(seed, newline="") as fh:
            rows = list(csv.DictReader(fh))
        cols = list(rows[0])
        con.execute(f"CREATE TABLE {seed.stem} ({', '.join(cols)})")
        con.executemany(
            f"INSERT INTO {seed.stem} VALUES ({', '.join('?' * len(cols))})",
            [[_typed(r[c]) for c in cols] for r in rows],
        )
    for model in MODEL_ORDER:
        sql = (project_dir / "models" / f"{model}.sql").read_text()
        sql = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
        con.execute(f"CREATE TABLE {Path(model).name} AS {_render(sql)}")
    con.commit()
    con.close()
    return db_path


class SQLiteWarehouse:
    dialect = "sqlite"

    def __init__(self, path: Path) -> None:
        self.path = path

    def query(self, sql: str) -> list[dict[str, Any]]:
        con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql).fetchall()]
        finally:
            con.close()
