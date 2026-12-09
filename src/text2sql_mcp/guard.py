"""Guard for the raw-SQL escape hatch: read-only, exposed models only, no PII columns."""

from __future__ import annotations

import re

from .catalog import Catalog

FORBIDDEN = re.compile(
    r"\b(insert|update|delete|merge|drop|alter|create|replace|truncate|grant|revoke|attach|detach|"
    r"pragma|copy|put|call|execute|exec|vacuum|unload|load_extension)\b",
    re.IGNORECASE,
)
TABLE_REF = re.compile(r"\b(?:from|join)\s+([A-Za-z_][\w.]*)", re.IGNORECASE)
CTE_NAME = re.compile(r"(?:\bwith|,)\s*([A-Za-z_]\w*)\s+as\s*\(", re.IGNORECASE)
MAX_ROWS = 500


class SQLRejected(ValueError):
    pass


def _strip(sql: str) -> str:
    sql = re.sub(r"--[^\n]*", " ", sql)
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    return sql.strip().rstrip(";").strip()


def check(sql: str, cat: Catalog) -> str:
    body = _strip(sql)
    scan = re.sub(r"'(?:[^']|'')*'", "''", body)
    if not body:
        raise SQLRejected("Empty SQL.")
    if ";" in scan:
        raise SQLRejected("Only a single statement is allowed.")
    if not re.match(r"^(select|with)\b", scan, re.IGNORECASE):
        raise SQLRejected("Only SELECT queries are allowed.")
    if m := FORBIDDEN.search(scan):
        raise SQLRejected(f"Forbidden keyword: {m.group(1).upper()}.")

    exposed = cat.exposed_models
    ctes = {c.lower() for c in CTE_NAME.findall(scan)}
    referenced = {t.split(".")[-1].lower() for t in TABLE_REF.findall(scan)} - ctes
    blocked = referenced - set(exposed)
    if blocked:
        raise SQLRejected(f"Not exposed to AI clients: {', '.join(sorted(blocked))}. Use list_models.")

    tokens = {t.lower() for t in re.findall(r"[A-Za-z_]\w*", scan)}
    for name in referenced:
        pii = exposed[name].pii_columns
        if hits := pii & tokens:
            raise SQLRejected(f"PII column(s) {', '.join(sorted(hits))} in {name} cannot be queried.")
        if pii and re.search(r"(^|[\s,(])(\w+\.)?\*(?!\s*\))", scan):
            raise SQLRejected(f"SELECT * is not allowed on {name} because it has PII columns.")

    m = re.search(r"\blimit\s+(\d+)\s*$", scan, re.IGNORECASE)
    if not m:
        body = f"{body}\nLIMIT {MAX_ROWS}"
    elif int(m.group(1)) > MAX_ROWS:
        body = body[: m.start()] + f"LIMIT {MAX_ROWS}"
    return body
