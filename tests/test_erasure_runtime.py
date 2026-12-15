"""schemabot erasure-test: the runtime deletion check."""

import io
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from schemabot.cli import main
from schemabot.erasure_test import PgVector, Qdrant, SetupError, run_erasure_test, to_text


class FakeStore:
    name = "fake"

    def __init__(self):
        self.ids: list[str] = []

    def count(self, canary):
        return self.ids.count(canary)


class Runner:
    """Stands in for subprocess.run: 'seed' adds the id to the store, 'delete' removes it."""

    def __init__(self, store, delete_works=True, seed_works=True, fail_delete=False):
        self.store, self.delete_works, self.seed_works, self.fail_delete = store, delete_works, seed_works, fail_delete
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        verb, ident = argv[0], argv[-1]

        class P:
            returncode, stdout, stderr = 0, "", ""

        if verb == "seed" and self.seed_works:
            self.store.ids += [ident, ident]
        if verb == "delete":
            if self.fail_delete:
                P.returncode, P.stderr = 3, "boom\nconnection refused"
            elif self.delete_works:
                self.store.ids = [i for i in self.store.ids if i != ident]
        return P


def run(store, runner, seed="seed --id {id}", delete="delete {id}"):
    return run_erasure_test("support-tickets", store, seed, delete, runner=runner, sleep=lambda s: None)


def test_deletion_that_works_passes():
    store = FakeStore()
    runner = Runner(store)
    r = run(store, runner)
    assert r.passed and r.seeded == 2 and r.remaining == 0 and not r.leftover and r.error is None
    assert runner.calls[0] == ["seed", "--id", r.canary] and r.canary.startswith("schemabot-canary-")
    assert "passed" in to_text(r)
    assert json.loads(r.to_json())["durationMs"] >= 0


def test_deletion_that_misses_the_store_fails():
    store = FakeStore()
    r = run(store, Runner(store, delete_works=False))
    assert not r.passed and r.remaining == 2 and r.leftover
    text = to_text(r)
    assert "FAILED" in text and "remove it by hand" in text


def test_canary_not_found_is_a_setup_error():
    store = FakeStore()
    r = run(store, Runner(store, seed_works=False))
    assert r.error and "cannot show anything" in r.error and not r.passed and not r.leftover


def test_failing_delete_command():
    store = FakeStore()
    r = run(store, Runner(store, fail_delete=True))
    assert "exited with 3: connection refused" in r.error and r.leftover


def test_commands_need_the_id_placeholder():
    store = FakeStore()
    r = run(store, Runner(store), seed="seed")
    assert "must contain {id}" in r.error


def test_pgvector_query():
    assert PgVector("dsn", "id").query() == (
        "SELECT count(*) FROM langchain_pg_embedding WHERE cmetadata->>'id' = %(id)s"
    )
    assert PgVector("dsn", "id", table="rag.chunks", metadata_column="meta").query().startswith("SELECT count(*) FROM rag.chunks")
    assert PgVector("dsn", "id", count_sql="SELECT count(*) FROM t WHERE doc = %(id)s").query().endswith("%(id)s")
    for bad in [dict(table="t; drop table x"), dict(metadata_column="m--"), dict(count_sql="SELECT 1")]:
        with pytest.raises(SetupError):
            PgVector("dsn", "id", **bad).query()
    with pytest.raises(SetupError):
        PgVector("dsn", "id'; --").query()


def test_qdrant_count_request():
    seen = {}

    def opener(req, timeout):
        seen["url"], seen["body"], seen["key"] = req.full_url, json.loads(req.data), req.get_header("Api-key")
        return io.BytesIO(json.dumps({"result": {"count": 3}}).encode())

    q = Qdrant("http://q:6333/", "tickets", "id", api_key="k", opener=opener)
    assert q.count("c1") == 3
    assert seen["url"] == "http://q:6333/collections/tickets/points/count"
    assert seen["body"]["filter"]["must"][0] == {"key": "id", "match": {"value": "c1"}} and seen["key"] == "k"
    with pytest.raises(SetupError):
        Qdrant("http://q", "bad/name", "id", opener=opener).count("c")


@pytest.fixture
def qdrant(tmp_path):
    """A tiny Qdrant stand-in whose points are the lines of a file."""
    points = tmp_path / "points.txt"
    points.write_text("")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            value = body["filter"]["must"][0]["match"]["value"]
            n = points.read_text().split().count(value)
            data = json.dumps({"result": {"count": n}}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", points
    server.shutdown()


def test_cli_end_to_end(repo, qdrant, tmp_path, capsys):
    url, points = qdrant
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "seed.py").write_text(f"import sys\nopen({str(points)!r}, 'a').write(sys.argv[1] + '\\n')\n")
    (scripts / "erase.py").write_text(
        f"import sys\np = {str(points)!r}\nkeep = [l for l in open(p).read().split() if l != sys.argv[1]]\nopen(p, 'w').write('\\n'.join(keep))\n"
    )
    noop = scripts / "noop.py"
    noop.write_text("")
    py = sys.executable
    out = tmp_path / "erasure.json"
    base = ["erasure-test", "--root", str(repo.root), "--contract", "support-tickets", "--store", "qdrant",
            "--url", url, "--collection", "tickets", "--wait", "0", "--seed-cmd", f"{py} {scripts / 'seed.py'} {{id}}"]
    assert main(base + ["--delete-cmd", f"{py} {scripts / 'erase.py'} {{id}}", "--json", str(out)]) == 0
    data = json.loads(out.read_text())
    assert data["passed"] and data["seeded"] == 1 and data["remaining"] == 0 and data["store"] == "qdrant"
    assert main(base + ["--delete-cmd", f"{py} {noop} {{id}}"]) == 1
    assert "FAILED" in capsys.readouterr().out


def test_cli_setup_errors(repo, capsys, monkeypatch):
    common = ["erasure-test", "--root", str(repo.root), "--seed-cmd", "s {id}", "--delete-cmd", "d {id}"]
    assert main(common + ["--contract", "nope", "--store", "qdrant"]) == 2
    assert main(common + ["--contract", "support-tickets", "--store", "qdrant"]) == 2
    assert "--url is required" in capsys.readouterr().err
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert main(common + ["--contract", "support-tickets", "--store", "pgvector"]) == 2
    assert "DATABASE_URL" in capsys.readouterr().err
