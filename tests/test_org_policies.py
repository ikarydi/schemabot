"""The org-wide policy pack (--org-policies), enforced on top of the repository's own."""

import json

import pytest

from schemabot.check import run_check
from schemabot.cli import main
from schemabot.contract import ContractError
from schemabot.findings import Severity
from schemabot.governance import load_org_policies
from schemabot.report import to_json, to_markdown
from schemabot.snapshot import GitRevision, WorkingTree

ONLY_LOCAL = "apiVersion: v1\nkind: PolicyPack\nallowedProviders:\n  - {classification: pii, providers: [local]}\n"


def check(repo, org, base="main"):
    return run_check(WorkingTree(repo.root), "contracts", GitRevision(repo.root, base), org_policies=org)


def new(result, rule):
    return [f for f in result.findings if f.rule == rule and not f.preexisting]


def test_org_pack_adds_rules(repo, tmp_path):
    org_file = tmp_path / "org" / "policies.yaml"
    org_file.parent.mkdir()
    org_file.write_text(ONLY_LOCAL)
    org = load_org_policies(org_file)
    assert org.org and len(org.sha256) == 64

    plain = run_check(WorkingTree(repo.root), "contracts")
    assert not [f for f in plain.findings if f.rule == "provider-not-allowed"]

    result = run_check(WorkingTree(repo.root), "contracts", org_policies=org)
    found = [f for f in result.findings if f.rule == "provider-not-allowed"]
    assert found and all("org policy pack" in f.message for f in found)
    assert result.fails(Severity.BREAKING)
    assert result.org_policies == {"path": "org policy pack (policies.yaml)", "sha256": org.sha256}


def test_org_pack_findings_on_the_base_are_preexisting(repo, tmp_path):
    # The org pack is outside the pull request, so a PR that changes nothing is not blamed.
    org_file = tmp_path / "org.yaml"
    org_file.write_text(ONLY_LOCAL)
    result = check(repo, load_org_policies(org_file))
    assert not new(result, "provider-not-allowed")
    assert any(f.rule == "provider-not-allowed" for f in result.findings)
    assert not result.fails(Severity.BREAKING)


def test_same_finding_from_both_packs_is_reported_once(repo, tmp_path):
    repo.write("policies.yaml", ONLY_LOCAL)
    org_file = tmp_path / "org.yaml"
    org_file.write_text(ONLY_LOCAL)
    result = run_check(WorkingTree(repo.root), "contracts", org_policies=load_org_policies(org_file))
    keys = [f.key() for f in result.findings]
    assert len(keys) == len(set(keys))


def test_org_pack_does_not_count_as_a_relaxation(repo, tmp_path):
    org_file = tmp_path / "org.yaml"
    org_file.write_text(ONLY_LOCAL)
    result = check(repo, load_org_policies(org_file))
    assert not [f for f in result.findings if f.rule.startswith("governance-relaxed")]


def test_missing_or_invalid_org_pack_is_an_error(tmp_path):
    with pytest.raises(ContractError):
        load_org_policies(tmp_path / "nope.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("forbiddenUses: nope\n")
    with pytest.raises(ContractError):
        load_org_policies(bad)


def test_reports_name_the_org_pack(repo, tmp_path):
    org_file = tmp_path / "org.yaml"
    org_file.write_text("apiVersion: v1\nkind: PolicyPack\n")
    org = load_org_policies(org_file)
    result = run_check(WorkingTree(repo.root), "contracts", org_policies=org)
    payload = json.loads(to_json(result))
    assert payload["orgPolicies"]["sha256"] == org.sha256
    assert "head" in payload
    assert "org-wide policy pack was enforced" in to_markdown(result)
    assert json.loads(to_json(run_check(WorkingTree(repo.root), "contracts")))["orgPolicies"] is None


def test_cli_org_policies(repo, tmp_path, capsys):
    missing = tmp_path / "missing.yaml"
    assert main(["check", "--root", str(repo.root), "--org-policies", str(missing)]) == 2
    assert "org policy pack not found" in capsys.readouterr().err

    org_file = tmp_path / "org.yaml"
    org_file.write_text(ONLY_LOCAL)
    out = tmp_path / "report.json"
    assert main(["check", "--root", str(repo.root), "--org-policies", str(org_file), "--json", str(out)]) == 1
    assert json.loads(out.read_text())["orgPolicies"]["path"].startswith("org policy pack")
    assert main(["validate", "--root", str(repo.root), "--org-policies", str(org_file)]) == 1
