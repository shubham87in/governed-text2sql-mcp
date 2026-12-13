"""Read governance and semantics straight from the dbt project YAML.

The dbt project is the single source of truth: `access`, `meta.ai_enabled` and `meta.pii`
decide what an AI client can see, and semantic models/metrics decide how numbers are computed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class Column:
    name: str
    description: str = ""
    data_type: str | None = None
    pii: bool = False
    tests: tuple[str, ...] = ()


@dataclass(frozen=True)
class Model:
    name: str
    description: str
    access: str
    ai_enabled: bool
    grain: str | None
    columns: dict[str, Column]
    large: bool = False  # meta.large_table: run_sql must filter it (cost guardrail)

    @property
    def exposed(self) -> bool:
        return self.access == "public" and self.ai_enabled

    @property
    def pii_columns(self) -> frozenset[str]:
        return frozenset(c for c, col in self.columns.items() if col.pii)


@dataclass(frozen=True)
class SemanticModel:
    name: str
    model: str
    entities: dict[str, str]  # entity name -> column
    primary_entity: str | None
    dimensions: dict[str, str]  # dimension name -> type
    measures: dict[str, tuple[str, str]]  # measure -> (agg, expr)
    time_dimension: str | None


@dataclass(frozen=True)
class Metric:
    name: str
    label: str
    description: str
    measure: str
    filter: str | None
    synonyms: tuple[str, ...] = ()  # config.meta.synonyms: business terms that mean this metric


@dataclass
class Catalog:
    models: dict[str, Model] = field(default_factory=dict)
    semantic_models: dict[str, SemanticModel] = field(default_factory=dict)
    metrics: dict[str, Metric] = field(default_factory=dict)

    @property
    def exposed_models(self) -> dict[str, Model]:
        return {n: m for n, m in self.models.items() if m.exposed}

    def measure_owner(self, measure: str) -> SemanticModel:
        for sm in self.semantic_models.values():
            if measure in sm.measures:
                return sm
        raise KeyError(measure)

    def dimension_owner(self, dimension: str) -> SemanticModel:
        for sm in self.semantic_models.values():
            if dimension in sm.dimensions:
                return sm
        raise KeyError(dimension)

    def dimensions(self) -> list[str]:
        return sorted({d for sm in self.semantic_models.values() for d in sm.dimensions})


def _ref(text: str) -> str:
    m = re.search(r"ref\(['\"](\w+)['\"]\)", text)
    return m.group(1) if m else text


def _test_names(tests: list[Any] | None) -> tuple[str, ...]:
    return tuple(t if isinstance(t, str) else next(iter(t)) for t in tests or [])


def load_catalog(project_dir: Path) -> Catalog:
    project = yaml.safe_load((project_dir / "dbt_project.yml").read_text())
    folder_access = {
        folder: cfg.get("+access", "protected")
        for folder, cfg in project.get("models", {}).get(project["name"], {}).items()
        if isinstance(cfg, dict)
    }
    cat = Catalog()
    for path in sorted((project_dir / "models").rglob("*.yml")):
        doc = yaml.safe_load(path.read_text()) or {}
        default_access = folder_access.get(path.parent.name, "protected")
        for m in doc.get("models", []):
            cfg = m.get("config", {})
            meta = cfg.get("meta", {})
            cols = {
                c["name"]: Column(
                    name=c["name"],
                    description=c.get("description", ""),
                    data_type=c.get("data_type"),
                    pii=bool(c.get("meta", {}).get("pii", False)),
                    tests=_test_names(c.get("data_tests") or c.get("tests")),
                )
                for c in m.get("columns", [])
            }
            cat.models[m["name"]] = Model(
                name=m["name"],
                description=m.get("description", ""),
                access=cfg.get("access", default_access),
                ai_enabled=bool(meta.get("ai_enabled", False)),
                grain=meta.get("grain"),
                columns=cols,
                large=bool(meta.get("large_table", False)),
            )
        for sm in doc.get("semantic_models", []):
            entities = {e["name"]: e.get("expr", e["name"]) for e in sm.get("entities", [])}
            primary = next((e["name"] for e in sm.get("entities", []) if e["type"] == "primary"), None)
            dims = {d["name"]: d["type"] for d in sm.get("dimensions", [])}
            cat.semantic_models[sm["name"]] = SemanticModel(
                name=sm["name"],
                model=_ref(sm["model"]),
                entities=entities,
                primary_entity=primary,
                dimensions=dims,
                measures={x["name"]: (x["agg"], x.get("expr", x["name"])) for x in sm.get("measures", [])},
                time_dimension=sm.get("defaults", {}).get("agg_time_dimension"),
            )
        for mt in doc.get("metrics", []):
            cat.metrics[mt["name"]] = Metric(
                name=mt["name"],
                label=mt.get("label", mt["name"]),
                description=mt.get("description", ""),
                measure=mt["type_params"]["measure"],
                filter=mt.get("filter"),
                synonyms=tuple((mt.get("config", {}).get("meta") or mt.get("meta") or {}).get("synonyms") or ()),
            )
    return cat
