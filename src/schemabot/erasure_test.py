"""``schemabot erasure-test``: prove at runtime that a deletion really reaches the vector store.

The static ``erasure-path-missing`` rule shows that the declared deletion function
*calls* a vector store delete. This test shows that it *works*, against a real store:

1. Run the team's seed command with a fresh canary id, so the canary goes through
   their own ingestion code and lands in the store with their own metadata.
2. Count the store's entries for the canary. It must be at least one, or the test
   proves nothing (the count query or the key is wrong).
3. Run the team's delete command with the same id: their erasure path.
4. Count again. Anything left is a failed erasure.

SchemaBot only reads the store; seeding and deleting are the team's commands, run
without a shell. It runs in the team's own CI with their secrets, typically on a
schedule, and writes a JSON result for the history kept by the SchemaBot App.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from typing import Callable, Protocol

from . import __version__

IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")
KEY = re.compile(r"^[A-Za-z0-9_.-]+$")


class SetupError(Exception):
    """The test could not run: bad options, an unreachable store, a failing seed."""


class Store(Protocol):
    name: str

    def count(self, canary: str) -> int: ...


@dataclass
class PgVector:
    """Counts rows in a pgvector table whose metadata key equals the canary.

    The defaults match LangChain's PGVector (``langchain_pg_embedding`` with a
    ``cmetadata`` JSONB column). ``count_sql`` overrides the query entirely; it
    must contain ``%(id)s``.
    """

    dsn: str
    key: str
    table: str = "langchain_pg_embedding"
    metadata_column: str = "cmetadata"
    count_sql: str | None = None
    name: str = "pgvector"

    def query(self) -> str:
        if self.count_sql:
            if "%(id)s" not in self.count_sql:
                raise SetupError("--count-sql must contain %(id)s")
            return self.count_sql
        for value, label in ((self.table, "--table"), (self.metadata_column, "--metadata-column")):
            if not IDENT.match(value):
                raise SetupError(f"{label} is not a plain SQL identifier: {value!r}")
        if not KEY.match(self.key):
            raise SetupError(f"--key has unexpected characters: {self.key!r}")
        return f"SELECT count(*) FROM {self.table} WHERE {self.metadata_column}->>'{self.key}' = %(id)s"

    def count(self, canary: str) -> int:
        sql = self.query()
        try:
            import psycopg
        except ImportError as exc:
            raise SetupError("pgvector needs psycopg: pip install 'schemabot[erasure]'") from exc
        try:
            with psycopg.connect(self.dsn, connect_timeout=15) as conn:
                row = conn.execute(sql, {"id": canary}).fetchone()
        except psycopg.Error as exc:
            raise SetupError(f"pgvector query failed: {exc}".splitlines()[0]) from exc
        return int(row[0]) if row else 0


@dataclass
class Qdrant:
    """Counts points in a Qdrant collection whose payload key equals the canary."""

    url: str
    collection: str
    key: str
    api_key: str | None = None
    name: str = "qdrant"
    opener: Callable = field(default=urllib.request.urlopen, repr=False)

    def count(self, canary: str) -> int:
        if not KEY.match(self.collection) or not KEY.match(self.key):
            raise SetupError("--collection and --key may only contain letters, digits, _ . -")
        body = json.dumps(
            {"filter": {"must": [{"key": self.key, "match": {"value": canary}}]}, "exact": True}
        ).encode()
        req = urllib.request.Request(
            f"{self.url.rstrip('/')}/collections/{self.collection}/points/count",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", **({"api-key": self.api_key} if self.api_key else {})},
        )
        try:
            with self.opener(req, timeout=15) as resp:
                data = json.loads(resp.read())
        except (urllib.error.URLError, ValueError) as exc:
            raise SetupError(f"qdrant count failed: {exc}") from exc
        return int(data.get("result", {}).get("count", 0))


@dataclass
class ErasureResult:
    contract: str
    store: str
    canary: str
    seeded: int = 0
    remaining: int | None = None
    passed: bool = False
    error: str | None = None
    duration_ms: int = 0
    version: str = __version__
    # Set when the canary is still in the store after a failed run.
    leftover: bool = False

    def to_json(self) -> str:
        data = asdict(self)
        data["durationMs"] = data.pop("duration_ms")
        return json.dumps(data, indent=2) + "\n"


def _run(template: str, canary: str, label: str, timeout: int, runner=subprocess.run) -> None:
    """Run a seed or delete command, with ``{id}`` replaced by the canary. No shell."""
    if "{id}" not in template:
        raise SetupError(f"--{label}-cmd must contain {{id}}")
    argv = [part.replace("{id}", canary) for part in shlex.split(template)]
    try:
        proc = runner(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SetupError(f"{label} command failed: {exc}") from exc
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or [""]
        raise SetupError(f"{label} command exited with {proc.returncode}: {tail[0][:300]}")


def run_erasure_test(
    contract: str,
    store: Store,
    seed_cmd: str,
    delete_cmd: str,
    wait_seconds: float = 2.0,
    timeout: int = 300,
    runner=subprocess.run,
    sleep=time.sleep,
) -> ErasureResult:
    canary = f"schemabot-canary-{uuid.uuid4()}"
    result = ErasureResult(contract=contract, store=store.name, canary=canary)
    started = time.monotonic()
    try:
        _run(seed_cmd, canary, "seed", timeout, runner)
        sleep(wait_seconds)  # stores that index asynchronously
        result.seeded = store.count(canary)
        if result.seeded == 0:
            raise SetupError(
                "the seeded canary was not found in the store, so the test cannot show anything; "
                "check the seed command, --key and the store options"
            )
        _run(delete_cmd, canary, "delete", timeout, runner)
        sleep(wait_seconds)
        result.remaining = store.count(canary)
        result.passed = result.remaining == 0
        result.leftover = not result.passed
    except SetupError as exc:
        result.error = str(exc)
        result.leftover = result.seeded > 0 and not result.passed
    result.duration_ms = int((time.monotonic() - started) * 1000)
    return result


def to_text(result: ErasureResult) -> str:
    if result.error:
        lines = [f"SchemaBot erasure test for `{result.contract}` could not run: {result.error}"]
    elif result.passed:
        lines = [
            f"SchemaBot erasure test for `{result.contract}` passed: {result.seeded} canary "
            f"{'entry' if result.seeded == 1 else 'entries'} in {result.store}, none left after the deletion."
        ]
    else:
        lines = [
            f"SchemaBot erasure test for `{result.contract}` FAILED: {result.remaining} of {result.seeded} "
            f"canary entries are still in {result.store} after the deletion."
        ]
    if result.leftover:
        lines.append(f"The canary `{result.canary}` is still in the store; remove it by hand.")
    return "\n".join(lines) + "\n"
