"""Guard for the raw-SQL escape hatch, built on a SQL parser (sqlglot).

The query is parsed in the warehouse's dialect and checked as a syntax tree, then regenerated from
that tree, so what runs is exactly what was checked. Anything that does not parse is rejected.

Safety rules:

- one statement, and it must be a query: no write, DDL, ATTACH, PRAGMA, COPY, CALL or other command
  anywhere in the tree (CTE bodies included);
- tables come from parsed, unqualified (or ``main.``) references (quoted, bracketed, parenthesised, comma joins, subqueries,
  set operations) and must be exposed models; CTE names are allowed, their bodies are checked;
- unknown functions, table-valued functions and file/system/catalog functions are rejected;
- PII columns are rejected however they are written, and so are ``*`` / ``t.*`` over a model with
  PII columns (``COUNT(*)`` is fine);
- a row limit is added when missing and clamped to ``MAX_ROWS``.

Cost rules (``rule`` starts with ``cost_``):

- cartesian joins (``CROSS JOIN``, a comma join or ``JOIN`` without a key equality) are rejected;
- a query over a large model (``meta.large_table: true`` in dbt) must filter that model in WHERE / ON,
  unless it is a plain row lookup with an explicit LIMIT (no aggregation, GROUP BY, DISTINCT,
  ORDER BY, window or set operation), where the database can stop reading after LIMIT rows.

Every rejection carries a ``rule`` id and a reason, which the service returns to the client.
"""

from __future__ import annotations

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from .catalog import Catalog

MAX_ROWS = 500
ALLOWED_SCHEMAS = frozenset({"", "main"})  # unqualified names, or the SQLite main schema


def _node_types(*names: str) -> tuple[type[exp.Expression], ...]:
    """Expression classes by name; names missing from the installed sqlglot version are skipped."""
    found = (getattr(exp, n, None) for n in names)
    return tuple(t for t in found if isinstance(t, type) and issubclass(t, exp.Expression))


# Any of these anywhere in the tree means the statement is not a plain read.
WRITE_NODES = _node_types(
    "Insert", "Update", "Delete", "Merge", "Drop", "Create", "Alter", "AlterTable", "TruncateTable",
    "Command", "Pragma", "Attach", "Detach", "Set", "Transaction", "Commit", "Rollback", "Use", "Copy",
    "LoadData", "Into", "Analyze", "Grant", "Revoke",
)  # fmt: skip

DENIED_FUNCTIONS = {
    "load_extension", "readfile", "writefile", "edit", "fts3_tokenizer", "zeroblob", "randomblob",
    "sqlite_compileoption_get", "sqlite_compileoption_used", "sqlite_offset", "sqlite_source_id",
    "sqlite_version", "read_csv", "read_csv_auto", "read_json", "read_json_auto", "read_parquet", "read_text",
    "read_blob", "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "lo_import", "lo_export", "dblink",
    "current_setting", "get_presigned_url", "build_scoped_file_url", "build_stage_file_url", "result_scan",
}  # fmt: skip
DENIED_PREFIXES = ("pragma_", "sqlite_", "read_", "pg_", "system$", "duckdb_")
SAFE_UNKNOWN_FUNCTIONS = {
    "strftime", "date", "time", "datetime", "julianday", "unixepoch", "printf", "format", "substr", "instr",
    "ifnull", "iif", "nullif", "total", "trim", "ltrim", "rtrim", "replace", "typeof", "date_trunc", "datediff",
    "dateadd", "to_date", "iff", "zeroifnull", "nvl", "split_part",
}  # fmt: skip

AGGREGATES: tuple[type[exp.Expression], ...] = (exp.AggFunc, exp.Window)


class SQLRejected(ValueError):
    """Raised when the escape hatch refuses a query. ``rule`` is a stable id for the check that fired."""

    def __init__(self, message: str, rule: str = "safety") -> None:
        super().__init__(message)
        self.rule = rule


def _parse(sql: str, dialect: str) -> exp.Expression:
    try:
        trees = [t for t in sqlglot.parse(sql, read=dialect) if t is not None]
    except SqlglotError as exc:
        raise SQLRejected(f"Could not parse the SQL ({type(exc).__name__}); refusing to run it.", "parse") from exc
    if not trees:
        raise SQLRejected("Empty SQL.", "parse")
    if len(trees) > 1:
        raise SQLRejected("Only a single statement is allowed.", "statement")
    return trees[0]


def _check_statement(tree: exp.Expression) -> exp.Query:
    if not isinstance(tree, exp.Query) or isinstance(tree, WRITE_NODES):
        raise SQLRejected("Only SELECT queries are allowed.", "statement")
    for node in tree.find_all(exp.Expression):
        if isinstance(node, WRITE_NODES):
            raise SQLRejected(f"{node.key.upper()} is not allowed inside a query.", "statement")
    for with_ in tree.find_all(exp.With):
        if with_.args.get("recursive"):
            raise SQLRejected("Recursive CTEs are not allowed.", "statement")
    return tree


def _function_name(fn: exp.Func) -> str:
    return (fn.name if isinstance(fn, exp.Anonymous) else fn.sql_name()).lower()


def _check_functions(tree: exp.Expression) -> None:
    for fn in tree.find_all(exp.Func):
        name = _function_name(fn)
        if name in DENIED_FUNCTIONS or name.startswith(DENIED_PREFIXES):
            raise SQLRejected(f"Function {name}() is not allowed.", "function")
        if isinstance(fn, exp.Anonymous) and name not in SAFE_UNKNOWN_FUNCTIONS:
            raise SQLRejected(f"Unknown function {name}() is not allowed.", "function")


def _referenced_models(tree: exp.Expression, cat: Catalog) -> dict[str, str]:
    """Map of alias (or name) -> exposed model name for every table reference. Rejects the rest."""
    exposed = cat.exposed_models
    ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    aliases: dict[str, str] = {}
    blocked: set[str] = set()
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            raise SQLRejected("Table functions are not allowed. Query exposed models.", "table")
        if table.catalog or table.db.lower() not in ALLOWED_SCHEMAS:
            raise SQLRejected(f"Schema-qualified table {table.sql()} is not allowed. Use the model name.", "table")
        name = table.name.lower()
        if name in ctes and not table.db:
            continue
        if name not in exposed:
            blocked.add(name)
            continue
        aliases[table.alias_or_name.lower()] = name
    if blocked:
        raise SQLRejected(f"Not exposed to AI clients: {', '.join(sorted(blocked))}. Use list_models.", "table")
    return aliases


def _check_pii(tree: exp.Expression, models: set[str], cat: Catalog) -> None:
    exposed = cat.exposed_models
    pii_by_model = {m: {c.lower() for c in exposed[m].pii_columns} for m in models}
    all_pii: set[str] = set()
    for cols in pii_by_model.values():
        all_pii |= cols
    if not all_pii:
        return
    with_pii = sorted(m for m, cols in pii_by_model.items() if cols)
    hits = sorted({c.name.lower() for c in tree.find_all(exp.Column) if c.name.lower() in all_pii})
    if hits:
        owners = sorted(m for m in with_pii if pii_by_model[m] & set(hits))
        raise SQLRejected(f"PII column(s) {', '.join(hits)} in {', '.join(owners)} cannot be queried.", "pii")
    for star in tree.find_all(exp.Star):
        if isinstance(star.parent, exp.Count):
            continue
        raise SQLRejected(f"SELECT * is not allowed on {', '.join(with_pii)} because it has PII columns.", "pii")


def _qualifiers(node: exp.Expression) -> set[str]:
    return {c.table.lower() for c in node.find_all(exp.Column) if c.table}


def _is_key_equality(cond: exp.Expression | None, alias: str | None = None) -> bool:
    """True if ``cond`` contains ``col = col`` (optionally with one side qualified by ``alias``)."""
    if cond is None:
        return False
    for eq in cond.find_all(exp.EQ):
        left, right = eq.left, eq.right
        if not (isinstance(left, exp.Column) and isinstance(right, exp.Column)):
            continue
        if alias is None:
            return True
        tables = {left.table.lower(), right.table.lower()}
        if alias in tables and len(tables) == 2:
            return True
    return False


def _check_cartesian(tree: exp.Expression) -> None:
    for select in tree.find_all(exp.Select):
        where = select.args.get("where")
        for join in select.args.get("joins") or []:
            if join.args.get("using") or (join.args.get("method") or "").upper() == "NATURAL":
                continue
            if (join.args.get("kind") or "").upper() == "CROSS":
                raise SQLRejected(
                    "Cartesian join (CROSS JOIN) rejected: it multiplies row counts. Join on a key.", "cost_cartesian"
                )
            if _is_key_equality(join.args.get("on")):
                continue
            target = join.this
            alias = target.alias_or_name.lower() if isinstance(target, exp.Expression) else ""
            if _is_key_equality(where, alias):
                continue
            raise SQLRejected(
                f"Cartesian join rejected: {alias or 'a joined table'} is joined without a key equality "
                "(add ON a.key = b.key).",
                "cost_cartesian",
            )


def _limit_value(query: exp.Expression) -> int | None:
    limit = query.args.get("limit")
    if not isinstance(limit, exp.Limit):
        return None
    value = limit.args.get("expression")
    if isinstance(value, exp.Literal) and value.is_int:
        return int(value.this)
    return None


def _is_plain_lookup(tree: exp.Expression) -> bool:
    """A query the database can stop reading after LIMIT rows: one SELECT, nothing that needs all rows."""
    if not isinstance(tree, exp.Select) or _limit_value(tree) is None:
        return False
    if any(tree.args.get(k) for k in ("group", "order", "distinct", "having", "joins")):
        return False
    return not any(True for _ in tree.find_all(*AGGREGATES)) and sum(1 for _ in tree.find_all(exp.Select)) == 1


def _check_large_tables(tree: exp.Expression, aliases: dict[str, str], cat: Catalog) -> None:
    large = {alias: model for alias, model in aliases.items() if cat.exposed_models[model].large}
    if not large or _is_plain_lookup(tree):
        return
    filtered: set[str] = set()
    for select in tree.find_all(exp.Select):
        local = {t.alias_or_name.lower() for t in select.find_all(exp.Table)}
        predicates = [select.args.get("where")] + [j.args.get("on") for j in select.args.get("joins") or []]
        for pred in predicates:
            if pred is None:
                continue
            cond = pred.this if isinstance(pred, exp.Where) else pred
            # A key-equality join condition is not a filter; any other predicate is.
            parts = list(cond.flatten()) if isinstance(cond, exp.And) else [cond]
            for part in parts:
                if (
                    isinstance(part, exp.EQ)
                    and isinstance(part.left, exp.Column)
                    and isinstance(part.right, exp.Column)
                ):
                    continue
                if not any(True for _ in part.find_all(exp.Column)):
                    continue  # WHERE 1=1 and friends filter nothing
                quals = _qualifiers(part)
                filtered |= quals & local if quals else local
    missing = sorted({model for alias, model in large.items() if alias not in filtered})
    if missing:
        raise SQLRejected(
            f"{', '.join(missing)} is a large table: add a WHERE filter on it (for example a date range), "
            "use query_metrics, or fetch sample rows with a plain SELECT ... LIMIT n.",
            "cost_unfiltered_scan",
        )


def check(sql: str, cat: Catalog, dialect: str = "sqlite") -> str:
    """Return a safe, regenerated version of ``sql`` or raise ``SQLRejected``."""
    tree = _check_statement(_parse(sql, dialect))
    aliases = _referenced_models(tree, cat)
    _check_functions(tree)
    _check_pii(tree, set(aliases.values()), cat)
    _check_cartesian(tree)
    _check_large_tables(tree, aliases, cat)
    current = _limit_value(tree)
    if current is None or current > MAX_ROWS:
        tree = tree.limit(MAX_ROWS)
    return tree.sql(dialect=dialect)
