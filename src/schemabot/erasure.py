"""Does the declared deletion reach the vector store?

A contract with ``governance.retention.erasure: true`` names the function that
erases a record (``deletion: ingest/tickets.py:delete_ticket``). This module
reads that function with ``ast``, never importing it, and follows the calls it
makes (module helpers, methods of the same class, and functions imported from
other files in the repository) until it finds a call that deletes from a
vector store:

- vector store clients and LangChain or LlamaIndex stores: ``.delete(ids=...)``,
  ``.adelete(...)``, ``.delete_by_id(...)``, ``.delete_ref_doc(...)``, ...;
- pgvector and other SQL stores: a ``DELETE FROM`` statement on a table that
  holds the vectors.

It is a static, best-effort check: it proves the code path exists, not that it
runs. A scheduled runtime test against the live store is planned separately.
"""

from __future__ import annotations

import ast
import posixpath
import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

from .snapshot import Snapshot

# Method names that only vector stores (and document indexes) use for deleting.
VECTOR_DELETE_METHODS = {
    "adelete", "delete_by_id", "delete_many", "delete_ref_doc", "adelete_ref_doc",
    "delete_nodes", "adelete_nodes", "delete_vectors", "delete_points", "delete_objects",
    "delete_documents", "delete_embeddings",
}
# ``.delete(...)`` counts when the receiver looks like a vector store or index ...
_STORE_NAME = re.compile(
    r"vector|index|store|collection|qdrant|pinecone|chroma|weaviate|milvus|lance|faiss|embedding|pgvector|opensearch|elastic",
    re.IGNORECASE,
)
# ... or when it is called with arguments that vector store clients use.
_STORE_KWARGS = {
    "ids", "filter", "where", "points_selector", "collection_name", "delete_all",
    "namespace", "ref_doc_id", "expr", "uuid", "uuids", "node_ids",
}
# A SQL table whose name says it holds vectors.
_VECTOR_TABLE = re.compile(r"embedding|vector|chunk", re.IGNORECASE)

MAX_DEPTH = 6

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True)
class DeleteRef:
    """A call that deletes from a vector store."""

    file: str
    line: int
    via: str


@dataclass
class ErasureTrace:
    target: str
    file: str | None = None
    line: int | None = None  # where the deletion function is defined
    error: str | None = None  # why the target could not be read
    deletes: list[DeleteRef] = field(default_factory=list)
    visited: list[str] = field(default_factory=list)  # functions followed, as file:name


def parse_target(target: str) -> tuple[str, str] | None:
    """``path/to/file.py:func`` or ``path/to/file.py:Class.method`` -> (path, qualname)."""
    path, sep, name = target.strip().rpartition(":")
    if not sep or not path.endswith(".py") or not re.fullmatch(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)?", name):
        return None
    return path, name


def _table_key(name: str) -> set[str]:
    name = name.strip().strip('"').lower()
    return {name, name.split(".")[-1]}


def _sql_deletes(text: str, vector_tables: set[str]) -> str | None:
    """The table a ``DELETE`` statement in ``text`` removes vectors from, if any."""
    if "delete" not in text.lower():
        return None
    try:
        statements = sqlglot.parse(text, read="postgres")
    except (ParseError, TokenError, ValueError):
        return None
    for stmt in statements:
        if not isinstance(stmt, exp.Delete):
            continue
        table = stmt.find(exp.Table)
        if table is None:
            continue
        full = ".".join(p for p in (table.db, table.name) if p)
        if _table_key(full) & vector_tables or _VECTOR_TABLE.search(table.name):
            return full
    return None


def _receiver(func: ast.expr) -> str:
    if isinstance(func, ast.Attribute):
        try:
            return ast.unparse(func.value)
        except Exception:  # pragma: no cover - ast.unparse handles any parsed node
            return ""
    return ""


def vector_delete(call: ast.Call, vector_tables: set[str]) -> str | None:
    """Describe ``call`` when it deletes from a vector store, else None."""
    func = call.func
    if isinstance(func, ast.Attribute):
        receiver = _receiver(func)
        if func.attr in VECTOR_DELETE_METHODS:
            return f"{receiver}.{func.attr}" if receiver else func.attr
        if func.attr == "delete":
            if _STORE_NAME.search(receiver) or any(kw.arg in _STORE_KWARGS for kw in call.keywords):
                return f"{receiver}.delete"
    for arg in [*call.args, *(kw.value for kw in call.keywords)]:
        for node in ast.walk(arg):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                table = _sql_deletes(node.value, vector_tables)
                if table:
                    return f"DELETE FROM {table}"
    return None


class _Module:
    def __init__(self, path: str, tree: ast.Module) -> None:
        self.path = path
        self.functions: dict[str, FunctionNode] = {}
        self.classes: dict[str, dict[str, FunctionNode]] = {}
        self.imports: dict[str, tuple[str, str | None, int]] = {}  # local name -> (module, attr, level)
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions[node.name] = node
            elif isinstance(node, ast.ClassDef):
                self.classes[node.name] = {
                    n.name: n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                }
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    self.imports[alias.asname or alias.name] = (node.module or "", alias.name, node.level)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    local = alias.asname or alias.name.split(".")[0]
                    module = alias.name if alias.asname else alias.name.split(".")[0]
                    self.imports[local] = (module, None, 0)

    def lookup(self, qualname: str) -> FunctionNode | None:
        cls, _, name = qualname.rpartition(".")
        if cls:
            return self.classes.get(cls, {}).get(name)
        return self.functions.get(name)


class _Tracer:
    def __init__(self, snapshot: Snapshot, vector_tables: set[str]) -> None:
        self.snapshot = snapshot
        self.vector_tables = vector_tables
        self._modules: dict[str, _Module | None] = {}
        self.deletes: list[DeleteRef] = []
        self.visited: list[str] = []

    def module(self, path: str) -> _Module | None:
        if path not in self._modules:
            text = self.snapshot.read_text(path)
            mod = None
            if text is not None:
                try:
                    mod = _Module(path, ast.parse(text, filename=path))
                except SyntaxError:
                    mod = None
            self._modules[path] = mod
        return self._modules[path]

    def resolve_module(self, importer: str, module: str, level: int) -> str | None:
        """The repository file for an import, or None when it is outside the repo."""
        parts = [p for p in module.split(".") if p]
        if level:
            base = posixpath.dirname(importer)
            for _ in range(level - 1):
                base = posixpath.dirname(base)
            roots = [base]
        else:
            # Absolute imports: try the importing file's folders, then the root and src/.
            roots, d = [], posixpath.dirname(importer)
            while True:
                roots.append(d)
                if not d:
                    break
                d = posixpath.dirname(d)
            roots.append("src")
        for root in roots:
            stem = posixpath.join(root, *parts) if parts else root
            for candidate in (f"{stem}.py", posixpath.join(stem, "__init__.py")):
                candidate = candidate.lstrip("/")
                if self.snapshot.read_text(candidate) is not None:
                    return candidate
        return None

    def follow(self, mod: _Module, func: FunctionNode, cls: str | None, depth: int) -> None:
        key = f"{mod.path}:{(cls + '.') if cls else ''}{func.name}"
        if key in self.visited or depth > MAX_DEPTH:
            return
        self.visited.append(key)
        for node in ast.walk(func):
            if not isinstance(node, ast.Call):
                continue
            via = vector_delete(node, self.vector_tables)
            if via:
                self.deletes.append(DeleteRef(mod.path, node.lineno, via))
                continue
            self._callee(mod, node.func, cls, depth)

    def _callee(self, mod: _Module, func: ast.expr, cls: str | None, depth: int) -> None:
        if isinstance(func, ast.Name):
            name = func.id
            if name in mod.functions:
                self.follow(mod, mod.functions[name], None, depth + 1)
            elif name in mod.imports:
                module, attr, level = mod.imports[name]
                if attr is not None:
                    self._imported(mod.path, module, attr, level, depth)
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            owner, name = func.value.id, func.attr
            if owner in ("self", "cls") and cls and name in mod.classes.get(cls, {}):
                self.follow(mod, mod.classes[cls][name], cls, depth + 1)
            elif owner in mod.classes and name in mod.classes[owner]:
                self.follow(mod, mod.classes[owner][name], owner, depth + 1)
            elif owner in mod.imports:
                module, attr, level = mod.imports[owner]
                # ``from . import vectors; vectors.purge()`` or ``import app.vectors as vectors``
                target = f"{module}.{attr}" if attr else module
                path = self.resolve_module(mod.path, target, level)
                other = self.module(path) if path else None
                if other and name in other.functions:
                    self.follow(other, other.functions[name], None, depth + 1)

    def _imported(self, importer: str, module: str, attr: str, level: int, depth: int) -> None:
        path = self.resolve_module(importer, module, level)
        other = self.module(path) if path else None
        if other is None:
            return
        if attr in other.functions:
            self.follow(other, other.functions[attr], None, depth + 1)
        elif attr in other.imports:  # re-exported from a package __init__
            module2, attr2, level2 = other.imports[attr]
            if attr2 is not None:
                self._imported(other.path, module2, attr2, level2, depth + 1)


def trace_deletion(snapshot: Snapshot, target: str, vector_tables: set[str] | None = None) -> ErasureTrace:
    """Follow ``target`` (``file.py:function``) to the vector store deletes it reaches."""
    trace = ErasureTrace(target=target)
    parsed = parse_target(target)
    if parsed is None:
        trace.error = "expected `path/to/file.py:function` or `path/to/file.py:Class.method`"
        return trace
    path, qualname = parsed
    trace.file = path
    tracer = _Tracer(snapshot, {k for t in (vector_tables or set()) for k in _table_key(t)})
    mod = tracer.module(path)
    if mod is None:
        exists = snapshot.read_text(path) is not None
        trace.error = f"`{path}` could not be parsed" if exists else f"`{path}` does not exist"
        return trace
    func = mod.lookup(qualname)
    if func is None:
        trace.error = f"`{path}` has no function `{qualname}`"
        return trace
    trace.line = func.lineno
    cls = qualname.rpartition(".")[0] or None
    tracer.follow(mod, func, cls, 0)
    trace.deletes = sorted(set(tracer.deletes), key=lambda d: (d.file, d.line))
    trace.visited = tracer.visited
    return trace
