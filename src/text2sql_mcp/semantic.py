"""Compile a metric request into SQL from the dbt semantic layer definitions.

The AI client never writes SQL for governed metrics: it picks metrics, dimensions and filters,
and this compiler produces the query. That is why answers match the dashboards.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field, field_validator

from .catalog import Catalog

GRAINS = ("day", "month", "year")
OPS = {"=", "!=", ">", ">=", "<", "<=", "in", "not in"}


class Filter(BaseModel):
    dimension: str
    op: str = "="
    value: Any

    @field_validator("op")
    @classmethod
    def _op(cls, v: str) -> str:
        if v.lower() not in OPS:
            raise ValueError(f"Unsupported operator {v!r}; use one of {sorted(OPS)}")
        return v.lower()


class MetricQuery(BaseModel):
    metrics: list[str] = Field(min_length=1)
    group_by: list[str] = Field(default_factory=list)
    time_grain: str | None = None
    filters: list[Filter] = Field(default_factory=list)
    start_date: str | None = None
    end_date: str | None = None
    order_by: str | None = None
    descending: bool = True
    limit: int = Field(default=100, ge=1, le=1000)


def _quote(v: Any) -> str:
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, int | float):
        return repr(v)
    return "'" + str(v).replace("'", "''") + "'"


def _date_literal(v: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        raise ValueError(f"Dates must be YYYY-MM-DD, got {v!r}")
    return f"'{v}'"


def _truncate(col: str, grain: str, dialect: str) -> str:
    if grain == "day":
        return col
    if dialect == "sqlite":
        return {"month": f"strftime('%Y-%m-01', {col})", "year": f"strftime('%Y-01-01', {col})"}[grain]
    return f"date_trunc('{grain}', {col})"


def compile_query(cat: Catalog, q: MetricQuery, dialect: str = "sqlite") -> str:
    unknown = [m for m in q.metrics if m not in cat.metrics]
    if unknown:
        raise ValueError(f"Unknown metric(s) {unknown}. Available: {sorted(cat.metrics)}")
    metrics = [cat.metrics[m] for m in q.metrics]
    owners = {cat.measure_owner(m.measure).name for m in metrics}
    if len(owners) != 1:
        raise ValueError("Metrics must come from the same semantic model in one query.")
    base = cat.semantic_models[owners.pop()]
    aliases = {base.name: "t0"}
    joins: list[str] = []

    def column(dim: str) -> str:
        owner = cat.dimension_owner(dim)
        if owner.name not in aliases:
            entity = owner.primary_entity
            if entity is None or entity not in base.entities:
                raise ValueError(f"Dimension {dim!r} cannot be joined to {base.name}.")
            alias = f"t{len(aliases)}"
            aliases[owner.name] = alias
            joins.append(
                f"LEFT JOIN {owner.model} AS {alias} ON t0.{base.entities[entity]} = {alias}.{owner.entities[entity]}"
            )
        return f"{aliases[owner.name]}.{dim}"

    def render_filter(expr: str) -> str:
        return re.sub(r"\{\{\s*Dimension\('(?:\w+__)?(\w+)'\)\s*\}\}", lambda m: column(m.group(1)), expr)

    select, group = [], []
    for dim in q.group_by:
        if dim not in cat.dimensions():
            raise ValueError(f"Unknown dimension {dim!r}. Available: {cat.dimensions()}")
        select.append(f"{column(dim)} AS {dim}")
        group.append(column(dim))
    if q.time_grain:
        if q.time_grain not in GRAINS or not base.time_dimension:
            raise ValueError(f"time_grain must be one of {GRAINS}")
        expr = _truncate(f"t0.{base.time_dimension}", q.time_grain, dialect)
        select.insert(0, f"{expr} AS metric_time")
        group.insert(0, expr)

    for m in metrics:
        agg, expr = base.measures[m.measure]
        value = f"t0.{expr}"
        if m.filter:
            value = f"CASE WHEN {render_filter(m.filter)} THEN {value} END"
        func = {
            "sum": "SUM",
            "count": "COUNT",
            "count_distinct": "COUNT(DISTINCT",
            "average": "AVG",
            "min": "MIN",
            "max": "MAX",
        }[agg]
        select.append(f"{func}({value}){')' if agg == 'count_distinct' else ''} AS {m.name}")

    where = []
    for f in q.filters:
        col = column(f.dimension) if f.dimension in cat.dimensions() else None
        if col is None:
            raise ValueError(f"Unknown filter dimension {f.dimension!r}")
        if f.op in {"in", "not in"}:
            values = f.value if isinstance(f.value, list) else [f.value]
            where.append(f"{col} {f.op.upper()} ({', '.join(_quote(v) for v in values)})")
        else:
            where.append(f"{col} {f.op} {_quote(f.value)}")
    if q.start_date and base.time_dimension:
        where.append(f"t0.{base.time_dimension} >= {_date_literal(q.start_date)}")
    if q.end_date and base.time_dimension:
        where.append(f"t0.{base.time_dimension} <= {_date_literal(q.end_date)}")

    sql = f"SELECT {', '.join(select)}\nFROM {base.model} AS t0"
    if joins:
        sql += "\n" + "\n".join(joins)
    if where:
        sql += "\nWHERE " + " AND ".join(where)
    if group:
        sql += "\nGROUP BY " + ", ".join(group)
    order = q.order_by or ("metric_time" if q.time_grain else q.metrics[0])
    if order not in {*q.metrics, *q.group_by, "metric_time"}:
        raise ValueError(f"order_by must be a selected metric or dimension, got {order!r}")
    direction = "DESC" if q.descending and order != "metric_time" else "ASC"
    sql += f"\nORDER BY {order} {direction}\nLIMIT {q.limit}"
    return sql
