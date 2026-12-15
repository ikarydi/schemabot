"""`schemabot inventory` and `schemabot evidence`."""

import csv
import io
import json

from schemabot.cli import main
from schemabot.contract import load_contracts
from schemabot.evidence import build_evidence, pr_number, write_evidence
from schemabot.governance import load_manifest
from schemabot.inventory import build_inventory, to_csv, to_markdown
from schemabot.snapshot import WorkingTree

from .conftest import git


def inventory(repo):
    head = WorkingTree(repo.root)
    contracts, _ = load_contracts(head, "contracts")
    return build_inventory(head, contracts, load_manifest(head, "ai-systems.yaml"))


def test_inventory_links_systems_datasets_and_providers(repo):
    inv = inventory(repo)
    [system] = inv.systems
    assert system.id == "support-copilot" and system.risk_class == "limited"
    assert {(p.name, p.region) for p in system.providers} >= {("openai", "eu"), ("anthropic", "eu")}
    tickets = next(d for d in inv.datasets if d.contract == "support-tickets")
    assert tickets.sensitive == {"customer_email": "pii"}
    assert tickets.retention_days == 365 and tickets.erasure
    assert tickets.deletion_reaches_vectors is True
    assert tickets.used_by == ["support-copilot"]
    assert "reaches the vector store" in to_markdown(inv)


def test_inventory_flags_a_deletion_that_misses_the_vectors(repo):
    repo.replace("ingest/tickets.py", "    vector_store.delete(ids=[str(ticket_id)])\n", "")
    tickets = next(d for d in inventory(repo).datasets if d.contract == "support-tickets")
    assert tickets.deletion_reaches_vectors is False
    assert "does NOT reach the vector store" in to_markdown(inventory(repo))


def test_inventory_csv_has_a_row_per_system_input_and_unused_dataset(repo):
    repo.replace("ai-systems.yaml", "inputs: [support-tickets, kb-articles]", "inputs: [support-tickets]")
    rows = list(csv.DictReader(io.StringIO(to_csv(inventory(repo)))))
    assert [(r["system"], r["dataset"]) for r in rows] == [("support-copilot", "support-tickets"), ("", "kb-articles")]
    assert rows[0]["sensitive_fields"] == "customer_email:pii"
    assert rows[0]["deletion_reaches_vectors"] == "true"


def test_inventory_without_a_manifest(repo, capsys):
    repo.delete("ai-systems.yaml")
    assert main(["inventory", "--root", str(repo.root), "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["systems"] == [] and len(data["datasets"]) == 2


def test_inventory_cli_writes_a_file(repo, tmp_path):
    out = tmp_path / "inv.md"
    assert main(["inventory", "--root", str(repo.root), "-o", str(out)]) == 0
    assert out.read_text().startswith("# AI data inventory")


def test_pr_number():
    assert pr_number("Merge pull request #12 from acme/branch") == 12
    assert pr_number("Add erasure check (#34)") == 34
    assert pr_number("Fix typo") is None


def _merge_pr(repo, number, change):
    git(repo.root, "checkout", "-q", "-b", f"pr{number}")
    change()
    repo.commit(f"change for {number}")
    git(repo.root, "checkout", "-q", "main")
    git(repo.root, "merge", "-q", "--no-ff", f"pr{number}", "-m", f"Merge pull request #{number} from acme/pr{number}")


def test_evidence_pack(repo, tmp_path):
    git(repo.root, "tag", "v1")
    _merge_pr(
        repo,
        7,
        lambda: repo.replace("contracts/support_tickets.yaml", "purposes: [support-search, agent-assist]", "purposes: [support-search, agent-assist, qa]"),
    )
    _merge_pr(repo, 8, lambda: repo.replace("ingest/tickets.py", "    vector_store.delete(ids=[str(ticket_id)])\n", ""))
    git(repo.root, "tag", "v2")
    reviews = tmp_path / "reviews"
    reviews.mkdir()
    (reviews / "7.json").write_text(json.dumps([{"user": {"login": "carol"}, "state": "APPROVED"}]))

    ev = build_evidence(repo.root, "contracts", reviews_dir=reviews)
    assert ev.revision and ev.date
    by_pr = {c.pull_request: c for c in ev.history}
    assert by_pr[7].approved_by == ["carol"]
    assert by_pr[7].files == ["contracts/support_tickets.yaml"]
    assert 8 not in by_pr  # only ingest code changed, no governed file
    assert by_pr[None].subject == "base"
    assert [r.tag for r in ev.releases] == ["v2", "v1"]
    v2, v1 = ev.releases
    assert v1.counts["breaking"] == 0
    assert "erasure-path-missing: support-tickets" in v2.blocking

    files = {p.name: p for p in write_evidence(ev, tmp_path / "pack")}
    assert set(files) == {"README.md", "inventory.json", "inventory.csv", "findings.json", "history.json", "releases.json"}
    readme = files["README.md"].read_text()
    assert "It is not a statement that any system complies" in readme
    assert "compliant" not in readme.lower()
    assert "GDPR Art. 17 (right to erasure)" in readme and "EU AI Act Art. 10" in readme
    assert "| #7 |" in readme and "carol" in readme
    assert "`erasure-path-missing`" in readme
    assert json.loads(files["history.json"].read_text())[0]["commit"] == ev.history[0].commit


def test_evidence_cli(repo, tmp_path, capsys):
    _merge_pr(repo, 3, lambda: repo.replace("contracts/kb_articles.yaml", "docs-search]", "docs-search, faq]"))
    assert main(["evidence", "--root", str(repo.root), "--list-prs"]) == 0
    assert capsys.readouterr().out == "3\n"
    assert main(["evidence", "--root", str(repo.root)]) == 2
    capsys.readouterr()
    assert main(["evidence", "--root", str(repo.root), "--out", str(tmp_path / "pack")]) == 0
    assert (tmp_path / "pack" / "README.md").exists()
    assert "not fetched" in (tmp_path / "pack" / "README.md").read_text()
