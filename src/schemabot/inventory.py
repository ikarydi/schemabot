"""The AI data inventory: which data feeds which AI system, for what, through whom.

Built from the contracts, ``ai-systems.yaml`` and the lineage graph on every
run, never stored. ``schemabot inventory`` prints it as Markdown, JSON or CSV,
and ``schemabot evidence`` includes it in the evidence pack.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import asdict, dataclass, field

from .contract import Contract
from .erasure import trace_deletion
from .extract import extract
from .governance import Manifest
from .lineage import build_lineage
from .rules import vector_tables
from .snapshot import Snapshot


@dataclass
class ProviderEntry:
    name: str
    role: str | None = None
    model: str | None = None
    region: str | None = None
    found_in: str = "manifest"  # "manifest", or file:line where the code calls it


@dataclass
class SystemEntry:
    id: str
    use: str
    purpose: str | None
    risk_class: str | None
    owner: str | None
    inputs: list[str] = field(default_factory=list)
    code: list[str] = field(default_factory=list)
    providers: list[ProviderEntry] = field(default_factory=list)
    training_calls: list[str] = field(default_factory=list)


@dataclass
class DatasetEntry:
    contract: str
    path: str
    source: str
    owner: str | None
    fields: int
    sensitive: dict[str, str] = field(default_factory=dict)  # field -> classification
    embedded: list[str] = field(default_factory=list)
    filter_keys: list[str] = field(default_factory=list)
    purposes: list[str] = field(default_factory=list)
    allowed_uses: list[str] = field(default_factory=list)
    allowed_providers: list[str] = field(default_factory=list)
    legal_basis: str | None = None
    residency: list[str] = field(default_factory=list)
    retention_days: int | None = None
    erasure: bool = False
    deletion: str | None = None
    # Whether the deletion reaches a vector store, by static trace; None when there is nothing to trace.
    deletion_reaches_vectors: bool | None = None
    approvers: list[str] = field(default_factory=list)
    used_by: list[str] = field(default_factory=list)


@dataclass
class Inventory:
    systems: list[SystemEntry] = field(default_factory=list)
    datasets: list[DatasetEntry] = field(default_factory=list)
    manifest: str | None = None

    def to_dict(self) -> dict:
        return {
            "manifest": self.manifest,
            "systems": [asdict(s) for s in self.systems],
            "datasets": [asdict(d) for d in self.datasets],
        }


def build_inventory(snapshot: Snapshot, contracts: list[Contract], manifest: Manifest | None) -> Inventory:
    inv = Inventory(manifest=manifest.path if manifest else None)
    used_by: dict[str, list[str]] = {}
    if manifest is not None:
        lineage = build_lineage(snapshot, contracts, manifest)
        for system, node in zip(manifest.systems, lineage.systems):
            providers = []
            seen: set[tuple] = set()
            for p in node.providers:
                if not p.declared and p.matches_declared and not (p.model or p.region):
                    continue  # the manifest already says it
                where = "manifest" if p.declared else f"{p.file}:{p.line}"
                key = (p.name, p.role, p.model, p.region, where)
                if key in seen:
                    continue
                seen.add(key)
                providers.append(ProviderEntry(p.name, p.role, p.model, p.region, where))
            inv.systems.append(
                SystemEntry(
                    id=system.id,
                    use=system.use,
                    purpose=system.purpose,
                    risk_class=system.risk_class,
                    owner=system.owner,
                    inputs=list(system.inputs),
                    code=node.files,
                    providers=providers,
                    training_calls=[f"{t.file}:{t.line}" for t in node.training],
                )
            )
            for cid in system.inputs:
                used_by.setdefault(cid, []).append(system.id)

    for c in sorted(contracts, key=lambda c: c.id):
        gov = c.governance
        reaches: bool | None = None
        if gov and gov.deletion and c.rag is not None:
            schema = extract(snapshot, c.source).schema
            trace = trace_deletion(snapshot, gov.deletion, vector_tables(c, schema))
            reaches = trace.error is None and bool(trace.deletes)
        inv.datasets.append(
            DatasetEntry(
                contract=c.id,
                path=c.path,
                source=f"{c.source.type}:{c.source.target}",
                owner=(gov.owner if gov and gov.owner else None) or c.owner,
                fields=len(c.fields),
                sensitive={f.name: f.classification or "" for f in c.fields if f.sensitive},
                embedded=list(c.rag.embed) if c.rag else [],
                filter_keys=list(c.rag.filter_keys) if c.rag else [],
                purposes=list(gov.purposes) if gov else [],
                allowed_uses=list(gov.allowed_uses) if gov else [],
                allowed_providers=list(gov.allowed_providers) if gov else [],
                legal_basis=gov.legal_basis if gov else None,
                residency=list(gov.residency) if gov else [],
                retention_days=gov.retention.days if gov and gov.retention else None,
                erasure=bool(gov and gov.retention and gov.retention.erasure),
                deletion=gov.deletion if gov else None,
                deletion_reaches_vectors=reaches,
                approvers=list(gov.approvers) if gov else [],
                used_by=used_by.get(c.id, []),
            )
        )
    return inv


def _list(items: list[str] | None) -> str:
    return ", ".join(items) if items else "—"


def _provider(p: ProviderEntry) -> str:
    details = ", ".join(x for x in (p.role, p.model, p.region and f"region {p.region}") if x)
    return p.name + (f" ({details})" if details else "") + ("" if p.found_in == "manifest" else f" [code: {p.found_in}]")


def _deletion(d: DatasetEntry) -> str:
    if not d.deletion:
        return "none declared" if d.erasure else "—"
    if d.deletion_reaches_vectors is None:
        return f"`{d.deletion}`"
    return f"`{d.deletion}` ({'reaches the vector store' if d.deletion_reaches_vectors else 'does NOT reach the vector store'})"


def _esc(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def to_markdown(inv: Inventory, heading: str = "#") -> str:
    h2 = heading + "#"
    lines = [f"{heading} AI data inventory", ""]
    if inv.manifest is None:
        lines += ["No AI systems manifest, so no AI systems are listed. Datasets are listed from the contracts.", ""]
    lines += [f"{h2} AI systems", ""]
    if inv.systems:
        lines += ["| System | Use | Purpose | Risk class | Owner | Inputs | Providers |", "|---|---|---|---|---|---|---|"]
        for s in inv.systems:
            lines.append(
                "| "
                + " | ".join(
                    _esc(x)
                    for x in (
                        f"`{s.id}`",
                        s.use,
                        s.purpose or "—",
                        s.risk_class or "not declared",
                        s.owner or "—",
                        _list([f"`{i}`" for i in s.inputs]),
                        "<br>".join(_provider(p) for p in s.providers) or "—",
                    )
                )
                + " |"
            )
    else:
        lines.append("None declared.")
    lines += ["", f"{h2} Datasets", ""]
    lines += [
        "| Dataset | Source | Owner | Sensitive fields | Embedded | Purposes | Allowed uses | Legal basis | Residency | Retention | Erasure path | Used by |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for d in inv.datasets:
        retention = f"{d.retention_days} days" if d.retention_days else "—"
        if d.erasure:
            retention += ", erasure"
        lines.append(
            "| "
            + " | ".join(
                _esc(x)
                for x in (
                    f"`{d.contract}`",
                    f"`{d.source}`",
                    d.owner or "—",
                    _list([f"{k} ({v})" for k, v in d.sensitive.items()]),
                    _list(d.embedded),
                    _list(d.purposes),
                    _list(d.allowed_uses),
                    d.legal_basis or "—",
                    _list(d.residency),
                    retention,
                    _deletion(d),
                    _list([f"`{u}`" for u in d.used_by]),
                )
            )
            + " |"
        )
    return "\n".join(lines) + "\n"


def to_json(inv: Inventory) -> str:
    return json.dumps(inv.to_dict(), indent=2, ensure_ascii=False) + "\n"


CSV_COLUMNS = [
    "system", "use", "purpose", "risk_class", "system_owner", "dataset", "source", "data_owner",
    "sensitive_fields", "embedded_fields", "allowed_purposes", "allowed_uses", "legal_basis",
    "residency", "retention_days", "erasure", "deletion", "deletion_reaches_vectors", "providers",
]


def to_csv(inv: Inventory) -> str:
    """One row per AI system and input dataset, plus a row for each dataset no system uses."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    datasets = {d.contract: d for d in inv.datasets}

    def row(s: SystemEntry | None, d: DatasetEntry | None, cid: str) -> list:
        return [
            s.id if s else "", s.use if s else "", (s.purpose or "") if s else "", (s.risk_class or "") if s else "",
            (s.owner or "") if s else "", cid,
            d.source if d else "", (d.owner or "") if d else "",
            ";".join(f"{k}:{v}" for k, v in d.sensitive.items()) if d else "",
            ";".join(d.embedded) if d else "", ";".join(d.purposes) if d else "",
            ";".join(d.allowed_uses) if d else "", (d.legal_basis or "") if d else "",
            ";".join(d.residency) if d else "", d.retention_days if d and d.retention_days else "",
            str(d.erasure).lower() if d else "", (d.deletion or "") if d else "",
            "" if not d or d.deletion_reaches_vectors is None else str(d.deletion_reaches_vectors).lower(),
            ";".join(_provider(p) for p in s.providers) if s else "",
        ]

    for s in inv.systems:
        for cid in s.inputs:
            writer.writerow(row(s, datasets.get(cid), cid))
    for d in inv.datasets:
        if not d.used_by:
            writer.writerow(row(None, d, d.contract))
    return buf.getvalue()
