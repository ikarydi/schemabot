"""Erasure and retention: the declared deletion must reach the vector store."""

import pytest

from schemabot.erasure import parse_target, trace_deletion
from schemabot.findings import Severity
from schemabot.snapshot import WorkingTree

from .test_check import check

VECTOR_DELETE = "    vector_store.delete(ids=[str(ticket_id)])\n"


def erasure_findings(result):
    return [f for f in result.findings if f.rule == "erasure-path-missing" and not f.preexisting]


def test_demo_deletion_reaches_the_vector_store(repo):
    trace = trace_deletion(WorkingTree(repo.root), "ingest/tickets.py:delete_ticket")
    assert trace.error is None
    [d] = trace.deletes
    assert d.via == "vector_store.delete" and d.file == "ingest/tickets.py"
    assert not erasure_findings(check(repo))


def test_deleting_only_the_row_is_breaking(repo):
    repo.replace("ingest/tickets.py", VECTOR_DELETE, "")
    result = check(repo)
    [f] = erasure_findings(result)
    assert f.contract == "support-tickets"
    assert f.file == "ingest/tickets.py" and f.line
    assert "never deletes from a vector store" in f.message
    assert result.fails(Severity.BREAKING)


def test_missing_deletion_is_breaking_when_erasure_is_required(repo):
    repo.replace("contracts/support_tickets.yaml", "  deletion: ingest/tickets.py:delete_ticket\n", "")
    [f] = erasure_findings(check(repo))
    assert "declares no `deletion`" in f.message
    assert f.file == "contracts/support_tickets.yaml"


def test_no_erasure_and_no_deletion_is_fine(repo):
    repo.replace("contracts/support_tickets.yaml", "  deletion: ingest/tickets.py:delete_ticket\n", "")
    repo.replace("contracts/support_tickets.yaml", "erasure: true", "erasure: false")
    assert not erasure_findings(check(repo))


@pytest.mark.parametrize(
    "target, message",
    [
        ("ingest/tickets.py:remove_ticket", "has no function `remove_ticket`"),
        ("ingest/gone.py:delete_ticket", "`ingest/gone.py` does not exist"),
        ("delete_ticket", "expected `path/to/file.py:function`"),
    ],
)
def test_unresolvable_deletion_is_breaking(repo, target, message):
    repo.replace("contracts/support_tickets.yaml", "ingest/tickets.py:delete_ticket", target)
    [f] = erasure_findings(check(repo))
    assert message in f.message


def test_deletion_through_a_module_helper(repo):
    repo.replace(
        "ingest/tickets.py",
        VECTOR_DELETE,
        "    _purge_vectors(vector_store, ticket_id)\n\n\n"
        "def _purge_vectors(store, ticket_id):\n"
        "    store.delete(ids=[str(ticket_id)])\n",
    )
    assert not erasure_findings(check(repo))


def test_deletion_through_an_imported_module(repo):
    repo.write(
        "ingest/vectors.py",
        "def purge(index, key):\n    index.delete(filter={'ticket_id': key})\n",
    )
    repo.replace("ingest/tickets.py", VECTOR_DELETE, "    purge(vector_store, ticket_id)\n")
    repo.replace(
        "ingest/tickets.py",
        "from langchain_core.documents import Document\n",
        "from langchain_core.documents import Document\n\nfrom .vectors import purge\n",
    )
    trace = trace_deletion(WorkingTree(repo.root), "ingest/tickets.py:delete_ticket")
    assert [(d.file, d.via) for d in trace.deletes] == [("ingest/vectors.py", "index.delete")]
    assert not erasure_findings(check(repo))


def test_deletion_through_an_absolute_module_import(repo):
    repo.write("ingest/vectors.py", "def purge(client, key):\n    client.delete(collection_name='t', points_selector=[key])\n")
    repo.replace("ingest/tickets.py", VECTOR_DELETE, "    vectors.purge(vector_store, ticket_id)\n")
    repo.replace(
        "ingest/tickets.py",
        "from langchain_core.documents import Document\n",
        "from langchain_core.documents import Document\n\nfrom ingest import vectors\n",
    )
    assert not erasure_findings(check(repo))


def test_class_method_target(repo):
    repo.write(
        "ingest/eraser.py",
        "class Eraser:\n"
        "    def erase(self, ticket_id):\n"
        "        self._rows(ticket_id)\n"
        "        self._vectors(ticket_id)\n\n"
        "    def _rows(self, ticket_id):\n"
        "        self.conn.execute('DELETE FROM public.support_tickets WHERE id = %s', (ticket_id,))\n\n"
        "    def _vectors(self, ticket_id):\n"
        "        self.qdrant.delete_vectors(ticket_id)\n",
    )
    repo.replace("contracts/support_tickets.yaml", "ingest/tickets.py:delete_ticket", "ingest/eraser.py:Eraser.erase")
    trace = trace_deletion(WorkingTree(repo.root), "ingest/eraser.py:Eraser.erase")
    assert [d.via for d in trace.deletes] == ["self.qdrant.delete_vectors"]
    assert not erasure_findings(check(repo))


def test_pgvector_delete_from_an_embeddings_table(repo):
    repo.replace(
        "ingest/tickets.py",
        VECTOR_DELETE,
        '    conn.execute("DELETE FROM public.ticket_embeddings WHERE ticket_id = %s", (ticket_id,))\n',
    )
    assert not erasure_findings(check(repo))


def test_pgvector_table_declared_in_the_index(repo):
    repo.replace(
        "ingest/tickets.py",
        VECTOR_DELETE,
        '    conn.execute("DELETE FROM search.ticket_docs WHERE ticket_id = %s", (ticket_id,))\n',
    )
    assert erasure_findings(check(repo))
    repo.replace("contracts/support_tickets.yaml", "    dimension: 1536\n", "    dimension: 1536\n    table: search.ticket_docs\n")
    assert not erasure_findings(check(repo))


def test_vectors_in_the_source_table_go_with_the_row(repo):
    repo.replace("ingest/tickets.py", VECTOR_DELETE, "")
    repo.write("migrations/003_embedding.sql", "ALTER TABLE public.support_tickets ADD COLUMN embedding vector(1536);\n")
    assert not erasure_findings(check(repo))


def test_django_style_row_delete_is_not_a_vector_delete(repo):
    repo.replace("ingest/tickets.py", VECTOR_DELETE, "    Ticket.objects.get(id=ticket_id).delete()\n    session.delete(row)\n")
    assert erasure_findings(check(repo))


def test_broken_deletion_on_the_base_is_preexisting(repo):
    repo.replace("ingest/tickets.py", VECTOR_DELETE, "")
    repo.commit("base without vector delete")
    repo.replace("ingest/tickets.py", '"""Erase a ticket', '"""Erase one ticket')
    result = check(repo)
    found = [f for f in result.findings if f.rule == "erasure-path-missing"]
    assert found and all(f.preexisting for f in found)
    assert not result.fails(Severity.BREAKING)


def test_shorter_retention_needs_a_purge(repo):
    repo.replace("contracts/support_tickets.yaml", "days: 365", "days: 90")
    result = check(repo)
    [f] = [f for f in result.findings if f.rule == "retention-shortened"]
    assert f.severity == Severity.REINDEX
    assert "365 days to 90 days" in f.message
    assert not result.fails(Severity.BREAKING) and result.fails(Severity.REINDEX)


def test_new_retention_limit_counts_as_shorter(repo):
    repo.replace("contracts/kb_articles.yaml", "  allowedUses: [rag, eval]\n", "  allowedUses: [rag, eval]\n  retention: {days: 30}\n")
    [f] = [f for f in check(repo).findings if f.rule == "retention-shortened"]
    assert f.contract == "kb-articles" and "no limit to 30 days" in f.message


def test_longer_retention_is_not_a_reindex(repo):
    repo.replace("contracts/support_tickets.yaml", "days: 365", "days: 730")
    assert not [f for f in check(repo).findings if f.rule == "retention-shortened"]


def test_fine_tuning_on_erasable_data_warns(repo):
    repo.replace("contracts/support_tickets.yaml", "allowedUses: [rag]", "allowedUses: [rag, finetune]")
    repo.replace("policies.yaml", "  - {classification: pii, uses: [finetune]}\n", "")
    repo.write(
        "ai-systems.yaml",
        repo.read("ai-systems.yaml")
        + "  - id: ticket-tuner\n    use: finetune\n    purpose: agent-assist\n    inputs: [support-tickets]\n    riskClass: limited\n",
    )
    result = check(repo)
    [f] = [f for f in result.findings if f.rule == "erasure-in-training"]
    assert f.system == "ticket-tuner" and f.severity == Severity.WARNING


def test_parse_target():
    assert parse_target("a/b.py:f") == ("a/b.py", "f")
    assert parse_target("a/b.py:C.m") == ("a/b.py", "C.m")
    assert parse_target("a/b.py") is None
    assert parse_target("a/b.txt:f") is None
