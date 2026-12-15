"""The evidence pack: what an auditor or a GRC tool needs to see about AI data use.

``schemabot evidence --out DIR`` writes:

- ``README.md``: the pack, for people;
- ``inventory.json`` and ``inventory.csv``: the AI data inventory;
- ``findings.json``: every rule's result at this revision;
- ``history.json``: each change to a contract, the AI systems manifest or the
  policy pack, the pull request it came from and who approved it;
- ``releases.json``: the findings at each recent release tag.

The pack is evidence for a review against the EU AI Act and the GDPR. It does
not, and cannot, say that a system complies with either.

Everything comes from the repository and its git history. Pull request
approvals come from review files fetched beforehand (``--reviews-dir``), so
SchemaBot itself makes no network calls.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import __version__
from .approvals import Reviews, load_reviews
from .check import run_check
from .contract import load_contracts
from .findings import CheckResult, Severity
from .governance import load_manifest
from .inventory import Inventory, build_inventory
from .inventory import to_csv as inventory_csv
from .inventory import to_json as inventory_json
from .inventory import to_markdown as inventory_markdown
from .report import to_json as findings_json
from .snapshot import GitRevision, Snapshot, SnapshotError, WorkingTree, git_toplevel

_PR = re.compile(r"^Merge pull request #(\d+)|\(#(\d+)\)\s*$")

DISCLAIMER = (
    "This pack is evidence for a review of how this repository's AI systems use data. "
    "It records what the code and its data contracts declare and what SchemaBot's deterministic "
    "checks found. It is not a statement that any system complies with the EU AI Act, the GDPR or "
    "any other law; that assessment needs people who know the system and its context."
)

# What the pack offers for each provision, and what it leaves to others.
MAPPING = [
    (
        "EU AI Act Art. 10 (data and data governance)",
        "Where each AI system's data comes from, what it is for, which fields are embedded or kept out, "
        "and the rules enforced on every change.",
        "Inventory: datasets and systems; findings",
        "Data quality, representativeness and bias examination.",
    ),
    (
        "EU AI Act Art. 11 and Annex IV (technical documentation)",
        "A description of each system's inputs, purpose, providers and models, generated from the repository.",
        "Inventory: AI systems",
        "Model design, performance metrics, human oversight measures.",
    ),
    (
        "EU AI Act Art. 12 (record-keeping)",
        "A record of every change to how data may be used, with the pull request and approvers.",
        "Change history",
        "Logs of the system's operation at runtime, which Art. 12 is mainly about.",
    ),
    (
        "EU AI Act Art. 6 and Annex III (risk classification)",
        "The risk class each team declared for its system.",
        "Inventory: AI systems (risk class)",
        "The classification itself is the team's assessment; SchemaBot only records it.",
    ),
    (
        "GDPR Art. 5(1)(b) (purpose limitation)",
        "Allowed purposes per dataset, and a blocking check that no AI system uses data for another purpose.",
        "Inventory: datasets (purposes); rule `purpose-not-allowed`",
        "Compatibility assessment for further processing.",
    ),
    (
        "GDPR Art. 5(1)(c) (data minimisation)",
        "Which fields are embedded, which must never be, and checks that code respects that.",
        "Inventory: datasets (embedded, sensitive); rules `never-embed-violation`, `embed-scope-exceeded`",
        "Whether the embedded fields are necessary for the purpose.",
    ),
    (
        "GDPR Art. 5(1)(e) (storage limitation)",
        "Declared retention per dataset, and a re-index finding when it gets shorter.",
        "Inventory: datasets (retention); rule `retention-shortened`",
        "That the purge actually runs on schedule.",
    ),
    (
        "GDPR Art. 17 (right to erasure)",
        "For each dataset that requires erasure, the deletion function and a static trace showing it reaches "
        "the vector store.",
        "Inventory: datasets (erasure path); rules `erasure-path-missing`, `erasure-in-training`",
        "A runtime test that a deletion removes the vectors; erasure from trained models.",
    ),
    (
        "GDPR Art. 25 (data protection by design)",
        "Data use rules checked automatically on every pull request, with changes to them gated on approval.",
        "Findings; change history; rule `governance-relaxed-unapproved`",
        "Security measures and organisational processes.",
    ),
    (
        "GDPR Art. 28 (processors)",
        "Every model provider each AI system sends data to, declared or found in code.",
        "Inventory: AI systems (providers); rules `provider-not-allowed`, `provider-undeclared`",
        "The processing agreements themselves.",
    ),
    (
        "GDPR Art. 30 (records of processing)",
        "Purposes, categories of data, recipients (providers), regions and retention for each dataset and "
        "system, as CSV.",
        "inventory.csv",
        "Controller and DPO details, security measures, data subject categories.",
    ),
    (
        "GDPR Art. 44 to 49 (international transfers)",
        "Allowed regions per dataset and the provider regions each system uses, checked on every change.",
        "Inventory: datasets (residency), AI systems (providers); rule `residency-violation`",
        "The legal basis for any transfer (adequacy, SCCs).",
    ),
]


@dataclass
class Change:
    commit: str
    date: str
    author: str
    subject: str
    files: list[str] = field(default_factory=list)
    pull_request: int | None = None
    approved_by: list[str] | None = None  # None: reviews not fetched


@dataclass
class Release:
    tag: str
    commit: str
    date: str
    counts: dict[str, int] = field(default_factory=dict)
    blocking: list[str] = field(default_factory=list)  # "rule: contract"
    error: str | None = None


@dataclass
class Evidence:
    revision: str | None
    date: str | None
    inventory: Inventory
    result: CheckResult
    history: list[Change] = field(default_factory=list)
    releases: list[Release] = field(default_factory=list)
    governed_files: list[str] = field(default_factory=list)


def _git(top: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(top), *args], capture_output=True, text=True, encoding="utf-8")
    if proc.returncode != 0:
        raise SnapshotError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc.stdout


def pr_number(subject: str) -> int | None:
    m = _PR.search(subject)
    return int(m.group(1) or m.group(2)) if m else None


def governed_files(snapshot: Snapshot, contracts_dir: str, systems: str, policies: str) -> list[str]:
    files = [f for f in snapshot.list_files(contracts_dir) if f.endswith((".yaml", ".yml"))]
    return sorted(files) + [p for p in (systems, policies) if snapshot.read_text(p) is not None]


def history(top: Path, prefix: str, files: list[str], rev: str = "HEAD") -> list[Change]:
    """Commits on the first-parent line that changed a governed file, newest first."""
    if not files:
        return []
    full = [f"{prefix}/{f}" if prefix else f for f in files]
    out = _git(top, "log", "--first-parent", "--format=%x1e%H%x1f%cI%x1f%an%x1f%s", "--name-only", rev, "--", *full)
    changes: list[Change] = []
    strip = len(prefix) + 1 if prefix else 0
    for record in out.split("\x1e"):
        if not record.strip():
            continue
        header, _, names = record.partition("\n")
        commit, date, author, subject = header.split("\x1f", 3)
        touched = sorted({n[strip:] for n in names.splitlines() if n.strip() and n in full})
        changes.append(Change(commit, date, author, subject, touched, pr_number(subject)))
    return changes


def _attach_reviews(changes: list[Change], reviews_dir: Path | None) -> None:
    if reviews_dir is None:
        return
    for change in changes:
        if change.pull_request is None:
            continue
        path = reviews_dir / f"{change.pull_request}.json"
        if path.exists():
            try:
                reviews: Reviews = load_reviews(path)
            except ValueError:
                continue
            change.approved_by = sorted(reviews.approved_by)


def releases(top: Path, prefix: str, contracts_dir: str, systems: str, policies: str, limit: int) -> list[Release]:
    tags = [t for t in _git(top, "tag", "--merged", "HEAD", "--sort=-v:refname").splitlines() if t][:limit]
    out: list[Release] = []
    for tag in tags:
        commit = _git(top, "rev-list", "-n", "1", tag).strip()
        date = _git(top, "log", "-1", "--format=%cI", commit).strip()
        rel = Release(tag, commit, date)
        try:
            snap = GitRevision(top, commit, prefix)
            if not snap.is_dir(contracts_dir):
                rel.error = f"no {contracts_dir} directory"
            else:
                result = run_check(snap, contracts_dir, None, systems, policies)
                rel.counts = {s.label: result.count(s) for s in Severity}
                rel.blocking = sorted(
                    {f"{f.rule}: {f.contract or f.system or f.file}" for f in result.findings if f.severity == Severity.BREAKING}
                )
        except (SnapshotError, OSError) as exc:
            rel.error = str(exc)
        out.append(rel)
    return out


def build_evidence(
    root: str | Path,
    contracts_dir: str,
    systems: str = "ai-systems.yaml",
    policies: str = "policies.yaml",
    reviews_dir: str | Path | None = None,
    release_limit: int = 10,
) -> Evidence:
    root = Path(root)
    head = WorkingTree(root)
    contracts, _ = load_contracts(head, contracts_dir)
    try:
        manifest = load_manifest(head, systems)
    except Exception:  # an invalid manifest shows up in the findings instead
        manifest = None
    result = run_check(head, contracts_dir, None, systems, policies)
    ev = Evidence(revision=None, date=None, inventory=build_inventory(head, contracts, manifest), result=result)
    ev.governed_files = governed_files(head, contracts_dir, systems, policies)
    top = git_toplevel(root)
    if top is not None:
        rel = root.resolve().relative_to(top).as_posix()
        prefix = "" if rel == "." else rel
        try:
            ev.revision = _git(top, "rev-parse", "HEAD").strip()
            ev.date = _git(top, "log", "-1", "--format=%cI", "HEAD").strip()
            ev.history = history(top, prefix, ev.governed_files)
            ev.releases = releases(top, prefix, contracts_dir, systems, policies, release_limit)
        except SnapshotError:
            pass  # a repository with no commits yet
    _attach_reviews(ev.history, Path(reviews_dir) if reviews_dir else None)
    return ev


def _esc(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def to_markdown(ev: Evidence) -> str:
    r = ev.result
    lines = [
        "# AI data use: evidence pack",
        "",
        f"> {DISCLAIMER}",
        "",
        "| | |",
        "|---|---|",
        f"| Revision | `{ev.revision or 'working tree, not a git commit'}` |",
        f"| Commit date | {ev.date or '—'} |",
        f"| Generated by | SchemaBot {__version__} |",
        f"| AI systems | {len(ev.inventory.systems)} |",
        f"| Datasets (contracts) | {len(ev.inventory.datasets)} |",
        "",
        "## Contents",
        "",
        "1. Current findings",
        "2. AI data inventory",
        "3. Change history and approvals",
        "4. Findings at each release",
        "5. Where this helps with the EU AI Act and the GDPR",
        "",
        "## 1. Current findings",
        "",
    ]
    counts = ", ".join(f"{r.count(s)} {s.label}" for s in (Severity.BREAKING, Severity.REINDEX, Severity.WARNING, Severity.INFO))
    lines += [f"All rules run at this revision: {counts}.", ""]
    notable = [f for f in r.findings if f.severity >= Severity.WARNING]
    if notable:
        lines += ["| Severity | Rule | About | Finding |", "|---|---|---|---|"]
        for f in notable:
            about = f.contract or f.system or f.file or ""
            lines.append(f"| {f.severity.label} | `{f.rule}` | `{_esc(about)}` | {_esc(f.message)} |")
    else:
        lines.append("No breaking, re-index or warning findings.")
    lines += ["", inventory_markdown(ev.inventory, heading="##").replace("## AI data inventory", "## 2. AI data inventory", 1)]
    lines += ["## 3. Change history and approvals", ""]
    if ev.history:
        lines += [
            "Every commit on the main line that changed a data contract, the AI systems manifest or the policy pack.",
            "",
            "| Date | Commit | Pull request | Author | Approved by | Files |",
            "|---|---|---|---|---|---|",
        ]
        for c in ev.history:
            pr = f"#{c.pull_request}" if c.pull_request else "direct commit"
            approved = "not fetched" if c.approved_by is None else (", ".join(c.approved_by) or "no approving review")
            if c.pull_request is None:
                approved = "—"
            lines.append(
                f"| {c.date[:10]} | `{c.commit[:7]}` | {pr} | {_esc(c.author)} | {_esc(approved)} | "
                + _esc(", ".join(f"`{f}`" for f in c.files))
                + " |"
            )
        if any(c.pull_request and c.approved_by is None for c in ev.history):
            lines += ["", "Approvals marked \"not fetched\" need `--reviews-dir`; see the README for the workflow."]
    else:
        lines.append("No git history available.")
    lines += ["", "## 4. Findings at each release", ""]
    if ev.releases:
        lines += ["| Release | Date | Breaking | Re-index | Warning | Blocking findings |", "|---|---|---|---|---|---|"]
        for rel in ev.releases:
            if rel.error:
                lines.append(f"| `{rel.tag}` | {rel.date[:10]} | | | | {_esc(rel.error)} |")
                continue
            c = rel.counts
            blocking = "<br>".join(f"`{b}`" for b in rel.blocking) or "—"
            lines.append(
                f"| `{rel.tag}` | {rel.date[:10]} | {c.get('breaking', 0)} | {c.get('re-index required', 0)} | "
                f"{c.get('warning', 0)} | {_esc(blocking)} |"
            )
    else:
        lines.append("No release tags found.")
    lines += [
        "",
        "## 5. Where this helps with the EU AI Act and the GDPR",
        "",
        "Which provisions this pack gives evidence for, where to find it, and what it does not cover. Whether "
        "and when each provision applies depends on the system, its risk class and the regulation's current "
        "timeline.",
        "",
        "| Provision | Evidence in this pack | Where | Not covered |",
        "|---|---|---|---|",
    ]
    lines += [f"| {a} | {b} | {c} | {d} |" for a, b, c, d in MAPPING]
    return "\n".join(lines) + "\n"


def write_evidence(ev: Evidence, out: str | Path) -> list[Path]:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    files = {
        "README.md": to_markdown(ev),
        "inventory.json": inventory_json(ev.inventory),
        "inventory.csv": inventory_csv(ev.inventory),
        "findings.json": findings_json(ev.result, None),
        "history.json": json.dumps([asdict(c) for c in ev.history], indent=2, ensure_ascii=False) + "\n",
        "releases.json": json.dumps([asdict(r) for r in ev.releases], indent=2, ensure_ascii=False) + "\n",
    }
    written = []
    for name, content in files.items():
        path = out / name
        path.write_text(content, encoding="utf-8")
        written.append(path)
    return written
