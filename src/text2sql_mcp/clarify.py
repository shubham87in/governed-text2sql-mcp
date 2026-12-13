"""Ambiguity guardrail: ask a clarifying question instead of guessing.

The check is deterministic and driven by the metric catalog that the dbt project defines:

- **ambiguous_metric**: the question uses a business term that several metrics claim (a metric's
  name, its label, or a synonym in ``config.meta.synonyms``), e.g. "sales" is both ``revenue`` and
  ``orders``, and no other term in the question settles which one is meant.
- **missing_time_range**: the question asks how a time-aware metric (its semantic model has an
  ``agg_time_dimension``) is *moving* ("trend", "recently", "growth"...) but gives no period. An
  unbounded total ("total revenue by region") is well defined and is not ambiguous.

The service runs the check when the client passes the user's question with a tool call, after the
SQL guard: a request that would be refused anyway is refused, not clarified. The response uses the
same dict shape as every tool result, with a ``clarification`` key instead of ``rows``/``error``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

AMBIGUOUS_METRIC = "ambiguous_metric"
MISSING_TIME_RANGE = "missing_time_range"

# Language, not catalog: words that make a question about change over time.
VAGUE_TIME = re.compile(
    r"\b(recent|recently|lately|latest|currently|these days|so far|over time|trend|trends|trending|"
    r"growth|grow|grows|grew|grown|growing|change|changed|changing|momentum)\b"
)
MONTHS = "january|february|march|april|may|june|july|august|september|october|november|december"
EXPLICIT_RANGE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b|\b(19|20)\d{2}\b|\b(since|between|until|before|after)\b|\bq[1-4]\b|"
    r"\b(ytd|mtd|qtd|year to date|month to date|today|yesterday)\b|"
    r"\b(last|past|this|previous|prior)\s+(\d+\s+)?(day|week|month|quarter|year)s?\b|"
    rf"\b({MONTHS})\b"
)


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9_ ]+", " ", text.lower().replace("_", " ")).split())


def metric_terms(metrics: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Business term → metrics it can mean, in catalog order. Built from name, label and synonyms."""
    terms: dict[str, list[str]] = {}
    for m in metrics:
        label = re.sub(r"\(.*?\)", "", m.get("label") or "")
        for raw in [m["name"], label, *(m.get("synonyms") or [])]:
            term = _norm(raw)
            if term and m["name"] not in terms.setdefault(term, []):
                terms[term].append(m["name"])
    return terms


@dataclass
class MetricMatch:
    resolved: list[str] = field(default_factory=list)  # metrics named by an unambiguous term
    ambiguous: dict[str, list[str]] = field(default_factory=dict)  # term → candidate metrics, unsettled

    @property
    def candidates(self) -> list[str]:
        return list(dict.fromkeys(m for ms in self.ambiguous.values() for m in ms))


def match_metrics(question: str, metrics: list[dict[str, Any]]) -> MetricMatch:
    """Find the metrics a question refers to. Longest terms match first, so "order volume" beats "volume"."""
    order = [m["name"] for m in metrics]
    text = f" {_norm(question)} "
    hits: list[list[str]] = []
    for term, names in sorted(metric_terms(metrics).items(), key=lambda kv: -len(kv[0])):
        pattern = f" {term} "
        while pattern in text:
            hits.append(names)
            text = text.replace(pattern, " | ", 1)
    resolved = {n for names in hits if len(names) == 1 for n in names}
    match = MetricMatch(resolved=[n for n in order if n in resolved])
    for names in hits:
        if len(names) > 1 and not resolved & set(names):
            match.ambiguous["/".join(names)] = names
    return match


def check(question: str, metrics: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return a clarification payload when the question is ambiguous, else None.

    ``metrics`` is ``DataService.list_metrics()["metrics"]``: name, label, synonyms, time_dimension.
    """
    match = match_metrics(question, metrics)
    reasons: list[str] = []
    asks: list[str] = []
    if match.ambiguous:
        reasons.append(AMBIGUOUS_METRIC)
        options = ", ".join(match.candidates)
        asks.append(f"Which metric do you mean: {options}?")
    in_play = set(match.resolved) | set(match.candidates)
    time_aware = [m["name"] for m in metrics if m["name"] in in_play and m.get("time_dimension")]
    q = question.lower()
    if time_aware and VAGUE_TIME.search(q) and not EXPLICIT_RANGE.search(q):
        reasons.append(MISSING_TIME_RANGE)
        asks.append("Which time range should I use (for example since 2026-06-01, or between two dates)?")
    if not reasons:
        return None
    candidates = match.candidates if match.ambiguous else match.resolved
    return {"reasons": reasons, "candidates": candidates, "message": " ".join(asks), "source": "guardrail"}
