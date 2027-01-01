"""The business rules a pull request's migrations can affect.

An optional link to a rules register: a folder of files that names each
business rule (a "decision"), who owns it, and which tables and columns it
reads. SchemaBot reads that folder and nothing else; it never runs the rules.
Without a register, nothing here runs and SchemaBot behaves exactly as before.

The register's format (``register.yml`` or ``register.toml``)::

    table:
      accounts: {key: id}
      lines: {key: id}
    field:
      tier: {lookup: accounts.tier, match: {id: lines.sold_to}}
    decision:
      discount: {rows: lines, rule: rules/discount.csv, owner: Sales operations}

A rule file is a CSV table whose header names the columns and fields it tests,
plus ``step``, ``effect`` and ``value``. ``[name]`` anywhere in it also counts as
a read. A rule file SchemaBot cannot read (another format, a Python rule) is
taken to read every column of the tables it can reach: finding one read too
many is safe, missing one is not.

When the register's tables are cubes of a semantic-layer model (``--register-model``),
each member is followed through its SQL to the physical columns behind it.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import sqlglot
import yaml
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

from .extract.sql import _Replay, _statements, same_table
from .findings import Finding, Severity
from .rules import RULES
from .snapshot import Snapshot

ALL = None  # in a set of columns: every column of the table

_CONTROL = {"step", "effect", "value", ""}
_REF = re.compile(r"\[([^\[\]]+)\]")


class RegisterError(Exception):
    pass


@dataclass
class BusinessRule:
    name: str
    owner: str | None
    file: str
    # physical table -> the columns the rule reads, or None for all of them
    reads: dict[str, set[str] | None] = field(default_factory=dict)


@dataclass
class Register:
    path: str
    sha256: str
    rules: list[BusinessRule] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    strict: bool = False


# --------------------------------------------------------------------- loading


def _read_raw(folder: Path) -> tuple[dict, str, bytes]:
    for name in ("register.yml", "register.yaml", "register.toml"):
        path = folder / name
        if not path.is_file():
            continue
        data = path.read_bytes()
        try:
            if name.endswith(".toml"):
                if sys.version_info < (3, 11):
                    raise RegisterError(f"{path}: reading register.toml needs Python 3.11 or newer; use register.yml")
                import tomllib

                raw = tomllib.loads(data.decode("utf-8"))
            else:
                raw = yaml.safe_load(data.decode("utf-8")) or {}
        except RegisterError:
            raise
        except Exception as exc:  # any parse error is a setup error
            raise RegisterError(f"{path}: {exc}") from None
        if not isinstance(raw, dict):
            raise RegisterError(f"{path}: expected sections such as table, field and decision")
        return raw, name, data
    raise RegisterError(f"{folder}: no register.yml or register.toml")


def _section(raw: dict, name: str, where: str) -> dict[str, dict]:
    entries = raw.get(name) or {}
    if not isinstance(entries, dict) or not all(isinstance(v, dict) for v in entries.values()):
        raise RegisterError(f"{where}: each entry under {name} must be a mapping")
    return entries


def _names_used(text: str | None) -> set[str] | None:
    """The columns and fields a rule table tests or takes a value from, or None if it cannot be read."""
    if text is None:
        return None
    try:
        header = {h.strip() for h in next(csv.reader(io.StringIO(text, newline="")), [])}
    except csv.Error:
        return None
    if not {"step", "effect", "value"} <= header:
        return None
    return (header - _CONTROL) | {r.strip() for r in _REF.findall(text)}


def _refs(value, tables: dict) -> set[tuple[str, str]]:
    """Every ``table.column`` written anywhere in a field's settings."""
    out: set[tuple[str, str]] = set()
    if isinstance(value, dict):
        for v in value.values():
            out |= _refs(v, tables)
    elif isinstance(value, (list, tuple)):
        for v in value:
            out |= _refs(v, tables)
    elif isinstance(value, str):
        for m in re.finditer(r"([A-Za-z_]\w*)\.([A-Za-z_]\w*)", value):
            if m.group(1) in tables:
                out.add((m.group(1), m.group(2)))
    return out


def _field_reads(name: str, fields: dict, tables: dict, rows: str, seen: set[str]) -> dict[str, set | None]:
    """What one field reads, following ``[other]`` fields in its formulas."""
    if name in seen:
        return {}
    seen.add(name)
    spec = fields[name]
    reads: dict[str, set | None] = {}
    for t, c in _refs(spec, tables):
        reads.setdefault(t, set()).add(c)
    # match pairs a column of the field's source table with a column of the rows
    source = next(
        (r[0] for key in ("lookup", "total", "top", "dated") if isinstance(spec.get(key), str)
         for r in _refs(spec[key], tables)),
        None,
    )
    match = spec.get("match")
    if source and isinstance(match, dict):
        reads.setdefault(source, set()).update(str(k) for k in match)
    for key in ("formula", "from", "until", "before"):
        text = spec.get(key)
        if not isinstance(text, str):
            continue
        for ref in _REF.findall(text):
            ref = ref.strip()
            if ref in fields:
                _merge(reads, _field_reads(ref, fields, tables, rows, seen))
            else:
                reads.setdefault(rows, set()).add(ref)
    return reads


def _merge(into: dict[str, set | None], more: dict[str, set | None]) -> None:
    for t, cols in more.items():
        if cols is ALL or into.get(t, set()) is ALL:
            into[t] = ALL
        else:
            into.setdefault(t, set()).update(cols)


def _rule_reads(decision: dict, fields: dict, tables: dict, text: str | None) -> dict[str, set | None]:
    """What one decision reads, in the register's own table and column names."""
    rows = decision["rows"]
    used = _names_used(text)
    reads: dict[str, set | None] = {}
    key = tables.get(rows, {}).get("key")
    keys = [key] if isinstance(key, str) else list(key or [])
    reads[rows] = set(keys)
    for fname, spec in fields.items():
        reaches_rows = any(t == rows for t, _ in _refs(spec.get("match", {}), tables))
        if used is None and reaches_rows or used is not None and fname in used:
            _merge(reads, _field_reads(fname, fields, tables, rows, set()))
    if used is None:
        for t in list(reads):
            reads[t] = ALL
        reads[rows] = ALL
    else:
        reads[rows].update(n for n in used if n not in fields)
    return reads


def load_register(
    folder: str | Path,
    model: str | Path | None = None,
    strict: bool = False,
) -> Register:
    """Read a rules register; raise RegisterError when it cannot be used."""
    root = Path(folder)
    if not root.is_dir():
        raise RegisterError(f"{folder}: rules register folder not found")
    raw, name, data = _read_raw(root)
    where = str(root / name)
    tables = _section(raw, "table", where)
    fields = _section(raw, "field", where)
    decisions = _section(raw, "decision", where)
    digest = hashlib.sha256(data)
    reg = Register(path=str(folder), sha256="", strict=strict)
    cubes = None
    if model is not None:
        cubes = CubeModel.load(Path(model))
        reg.warnings.extend(cubes.warnings)

    resolved = root.resolve()
    for dname, decision in decisions.items():
        rows = decision.get("rows")
        if rows not in tables:
            raise RegisterError(f"{where}: decision {dname} reads rows from unknown table {rows!r}")
        text = None
        rel = str(decision.get("rule", ""))
        path = (resolved / rel).resolve()
        if rel and path.is_relative_to(resolved) and path.is_file():
            content = path.read_bytes()
            digest.update(rel.encode() + b"\0" + content)
            try:
                text = content.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = None
        else:
            reg.warnings.append(f"decision {dname}: rule file {rel!r} not found; taken to read whole tables")
        if text is not None and _names_used(text) is None:
            reg.warnings.append(f"decision {dname}: {rel} is not a rule table; taken to read whole tables")
        reads = _rule_reads(decision, fields, tables, text)
        physical: dict[str, set | None] = {}
        for t, cols in reads.items():
            if cubes is not None:
                _merge(physical, cubes.physical(t, cols, reg.warnings))
            else:
                _merge(physical, {t: cols})
        owner = decision.get("owner")
        reg.rules.append(BusinessRule(dname, str(owner) if owner else None, rel, physical))
    reg.sha256 = digest.hexdigest()
    reg.warnings = list(dict.fromkeys(reg.warnings))
    return reg


# ------------------------------------------------------------------ cube model


@dataclass
class _Cube:
    name: str
    table: str | None  # physical table; None when the cube is built from a query
    query_tables: list[str]
    members: dict[str, dict]
    joins: list[dict]


class CubeModel:
    """Cubes read from YAML model files, to follow a member to the columns behind it."""

    def __init__(self) -> None:
        self.cubes: dict[str, _Cube] = {}
        self.warnings: list[str] = []

    @classmethod
    def load(cls, folder: Path) -> "CubeModel":
        model = cls()
        if not folder.is_dir():
            raise RegisterError(f"{folder}: semantic model folder not found")
        files = sorted(p for p in folder.rglob("*") if p.suffix in (".yml", ".yaml"))
        if any(p.suffix == ".js" for p in folder.rglob("*")):
            model.warnings.append("JavaScript model files are not read; their cubes count as whole tables")
        for path in files:
            try:
                doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except Exception as exc:
                raise RegisterError(f"{path}: {exc}") from None
            for cube in (doc.get("cubes") or []) if isinstance(doc, dict) else []:
                if not isinstance(cube, dict) or "name" not in cube:
                    continue
                members = {}
                for kind in ("dimensions", "measures", "segments"):
                    for m in cube.get(kind) or []:
                        if isinstance(m, dict) and "name" in m:
                            members[str(m["name"])] = m
                query_tables: list[str] = []
                if cube.get("sql") and not cube.get("sql_table"):
                    query_tables = _tables_in(str(cube["sql"]))
                model.cubes[str(cube["name"])] = _Cube(
                    name=str(cube["name"]),
                    table=str(cube["sql_table"]) if cube.get("sql_table") else None,
                    query_tables=query_tables,
                    members=members,
                    joins=[j for j in cube.get("joins") or [] if isinstance(j, dict)],
                )
        return model

    def physical(self, cube: str, members: set[str] | None, warnings: list[str]) -> dict[str, set | None]:
        """The physical columns behind some members of a cube; None for all of a table's columns."""
        c = self.cubes.get(cube)
        if c is None:
            warnings.append(f"table {cube} is not a cube of the model; read as a database table")
            return {cube: members}
        out: dict[str, set | None] = {}
        if members is ALL:
            for t in self._tables(c):
                out[t] = ALL
            return out
        seen: set[tuple[str, str]] = set()
        for m in members:
            _merge(out, self._member(c, m, seen, warnings))
        return out

    def _tables(self, c: _Cube) -> list[str]:
        return [c.table] if c.table else (c.query_tables or [c.name])

    def _whole(self, c: _Cube) -> dict[str, set | None]:
        return {t: ALL for t in self._tables(c)}

    def _member(self, c: _Cube, name: str, seen: set, warnings: list[str]) -> dict[str, set | None]:
        if (c.name, name) in seen:
            return {}
        seen.add((c.name, name))
        if c.table is None:
            return self._whole(c)
        member = c.members.get(name)
        if member is None:
            return {c.table: {name}}  # a plain column used as a member
        texts = [str(member["sql"])] if member.get("sql") is not None else []
        texts += [str(f["sql"]) for f in member.get("filters") or [] if isinstance(f, dict) and f.get("sql")]
        if not texts:
            # count without sql: the rows of the table; its key says which
            keys = [n for n, m in c.members.items() if m.get("primary_key")]
            return {c.table: set(keys)}
        out: dict[str, set | None] = {}
        for text in texts:
            _merge(out, self._sql(c, text, seen, warnings))
        return out

    def _sql(self, c: _Cube, text: str, seen: set, warnings: list[str]) -> dict[str, set | None]:
        out: dict[str, set | None] = {}
        crossed: set[str] = set()

        def member_ref(m: re.Match) -> str:
            a, b = m.group(1), m.group(2)
            if b is None:  # {name}: a member of this cube, or a cube
                if a == "CUBE" or a in self.cubes:
                    return m.group(0)
                _merge(out, self._member(c, a, seen, warnings))
            else:
                other = c if a == "CUBE" else self.cubes.get(a)
                if other is None:
                    warnings.append(f"cube {c.name}: unknown reference {{{a}.{b}}}")
                    return "NULL"
                if other is not c:
                    crossed.add(other.name)
                _merge(out, self._member(other, b, seen, warnings))
            return "NULL"

        def column_ref(m: re.Match) -> str:
            a, col = m.group(1), m.group(2)
            other = c if a == "CUBE" else self.cubes.get(a)
            if other is None:
                return m.group(0)
            if other is not c:
                crossed.add(other.name)
            if other.table is None:
                _merge(out, self._whole(other))
            else:
                out.setdefault(other.table, set()).add(col)
            return "NULL"

        rest = re.sub(r"\$?\{(\w+)\}\.(\w+)", column_ref, text)
        rest = re.sub(r"\$?\{(\w+)(?:\.(\w+))?\}", member_ref, rest)
        try:
            parsed = sqlglot.parse_one(rest, read="postgres")
        except (ParseError, TokenError, ValueError):
            warnings.append(f"cube {c.name}: could not read SQL {text!r}; taken to read the whole table")
            return {c.table: ALL} if c.table else self._whole(c)
        for col in parsed.find_all(exp.Column):
            if col.table:
                continue
            out.setdefault(c.table, set()).add(col.name)
        for name in crossed:
            for owner, target in ((c, name), (self.cubes[name], c.name)):
                for i, j in enumerate(owner.joins):
                    if j.get("name") != target or not j.get("sql") or ("join", owner.name, i) in seen:
                        continue
                    seen.add(("join", owner.name, i))
                    _merge(out, self._sql(owner, str(j["sql"]), seen, warnings))
        return out


def _tables_in(sql: str) -> list[str]:
    try:
        parsed = sqlglot.parse_one(sql, read="postgres")
    except (ParseError, TokenError, ValueError):
        return []
    return sorted({t.sql(dialect="postgres").replace('"', "") for t in parsed.find_all(exp.Table)})


# ------------------------------------------------------------- what changed


@dataclass
class Change:
    kind: str  # removed | retyped | rewritten
    table: str
    column: str | None  # None: the whole table
    file: str
    detail: str


def _replay(snapshot: Snapshot, locations: list[str], dialect: str) -> _Replay:
    replay = _Replay()
    for location in locations:
        for path in (f for f in snapshot.list_files(location) if f.endswith(".sql")):
            for stmt in _statements(snapshot.read_text(path) or "", dialect, path, []):
                replay.apply(stmt, path)
    return replay


def _target(node: exp.Expression | None) -> str:
    while isinstance(node, exp.Schema):
        node = node.this
    if isinstance(node, exp.Table):
        return ".".join(p for p in (node.args.get("db") and node.db, node.name) if p)
    return ""


_SCHEMA_ONLY = tuple(
    getattr(exp, n) for n in ("Create", "Drop", "Comment", "Transaction", "Commit", "Rollback", "Set", "Grant", "Analyze")
    if hasattr(exp, n)
)
# Statements that change no row a rule reads.
_SAFE_COMMANDS = {"GRANT", "REVOKE", "ANALYZE", "VACUUM", "COMMENT", "SET", "RESET", "BEGIN", "COMMIT", "CREATE", "DROP"}


def _rewrites(stmt: exp.Expression, path: str) -> list[Change]:
    """What a statement does to existing rows, besides reshaping tables."""
    alter = getattr(exp, "Alter", None) or getattr(exp, "AlterTable")
    if isinstance(stmt, exp.Update):
        table = _target(stmt.this)
        cols = [e.this.name for e in stmt.expressions if isinstance(e, exp.EQ) and isinstance(e.this, exp.Column)]
        if not cols:
            return [Change("rewritten", table, None, path, "updates rows of")]
        return [Change("rewritten", table, c, path, "updates") for c in cols]
    if isinstance(stmt, exp.Delete):
        return [Change("rewritten", _target(stmt.this), None, path, "deletes rows of")]
    if isinstance(stmt, exp.Insert):
        return [Change("rewritten", _target(stmt.this), None, path, "inserts rows into")]
    if type(stmt).__name__ in ("Merge", "TruncateTable"):
        tables = [_target(t) for t in (stmt.args.get("expressions") or [stmt.this])]
        return [Change("rewritten", t, None, path, "rewrites rows of") for t in tables if t]
    if isinstance(stmt, (alter, *_SCHEMA_ONLY, exp.Select)):
        return []
    if isinstance(stmt, exp.Command) and str(stmt.this).upper() in _SAFE_COMMANDS:
        return []
    # A statement SchemaBot does not understand (DO blocks, COPY, procedure calls) may touch anything.
    first = stmt.sql()[:60]
    return [Change("rewritten", "*", None, path, f"runs a statement SchemaBot cannot follow (`{first}`), which may change")]


def schema_changes(
    base: Snapshot, head: Snapshot, locations: list[str], dialect: str = "postgres"
) -> tuple[list[Change], list[str]]:
    """Columns the pull request removes or retypes, and rows its new or edited migrations rewrite."""
    notes: list[str] = []
    before, after = _replay(base, locations, dialect), _replay(head, locations, dialect)
    changes: list[Change] = []
    for name, old in before.tables.items():
        key = after.find(name)
        if key is None:
            changes.append(Change("removed", name, None, old.origin, "drops or renames the table"))
            continue
        new = after.tables[key]
        for cname, col in old.columns.items():
            now = new.columns.get(cname)
            if now is None:
                changes.append(Change("removed", name, cname, new.origin, "drops or renames the column"))
            elif now.raw_type.lower() != col.raw_type.lower():
                changes.append(
                    Change("retyped", name, cname, new.origin, f"changes its type from {col.raw_type} to {now.raw_type}")
                )
    for location in locations:
        for path in (f for f in head.list_files(location) if f.endswith(".sql")):
            text = head.read_text(path) or ""
            if base.read_text(path) == text:
                continue
            for stmt in _statements(text, dialect, path, notes):
                changes.extend(_rewrites(stmt, path))
    return changes, notes


# ------------------------------------------------------------------ findings


def _hits(change: Change, rule: BusinessRule) -> list[str]:
    """The ``table.column`` reads of a rule that a change touches."""
    out = []
    for table, cols in rule.reads.items():
        if change.table != "*" and not same_table(change.table, table):
            continue
        if change.column is None or cols is ALL:
            label = table if cols is ALL or change.table == "*" else f"{table} ({', '.join(sorted(cols))})"
            out.append(label)
        elif change.column in cols:
            out.append(f"{table}.{change.column}")
    return out


def impact(register: Register, changes: list[Change]) -> list[Finding]:
    """One finding per business rule and kind of change, naming what it reads that changed."""
    grouped: dict[tuple[str, str], tuple[BusinessRule, list[tuple[Change, str]]]] = {}
    for rule in register.rules:
        for change in changes:
            for hit in _hits(change, rule):
                grouped.setdefault((rule.name, change.kind), (rule, []))[1].append((change, hit))
    findings = []
    owner_hint = "ask its owner ({owner}) to review"
    for (_, kind), (rule, hits) in sorted(grouped.items()):
        rid = f"rule-input-{kind}"
        sev = Severity.BREAKING if register.strict else RULES[rid].severity
        what = "; ".join(dict.fromkeys(f"`{c.file}` {c.detail} `{h}`" for c, h in hits))
        lead = {
            "removed": "can no longer run",
            "retyped": "reads a column whose type changed",
            "rewritten": "reads data this PR rewrites",
        }[kind]
        who = owner_hint.format(owner=rule.owner) if rule.owner else "ask its owner to review"
        hint = (
            "Update the rule before merging, or keep the column."
            if kind == "removed"
            else f"Run the rule on a copy of the data with this change applied and compare the answers, and {who}."
        )
        findings.append(
            Finding(
                rule=rid,
                severity=sev,
                message=f"Business rule `{rule.name}`"
                + (f" (owner: {rule.owner})" if rule.owner else "")
                + f" {lead}: {what}.",
                field=", ".join(dict.fromkeys(h for _, h in hits)),
                file=hits[0][0].file,
                decision=rule.name,
                owner=rule.owner,
                hint=hint,
            )
        )
    return findings

