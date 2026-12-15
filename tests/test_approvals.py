"""Relaxed governance needs a review from the approvers declared on the base branch."""

import json

import pytest

from schemabot.approvals import Reviews, check_approvers, load_reviews
from schemabot.check import run_check
from schemabot.cli import main
from schemabot.findings import Severity
from schemabot.snapshot import GitRevision, WorkingTree


def check(repo, reviews=None):
    return run_check(WorkingTree(repo.root), "contracts", GitRevision(repo.root, "main"), reviews=reviews)


def approval_findings(result):
    return [f for f in result.findings if f.rule.startswith("governance-relaxed")]


def approved(*logins, teams=None):
    return Reviews.from_data(
        {"reviews": [{"user": {"login": u}, "state": "APPROVED"} for u in logins], "teams": teams or {}}
    )


def widen_purposes(repo):
    repo.replace("contracts/support_tickets.yaml", "purposes: [support-search, agent-assist]", "purposes: [support-search, agent-assist, marketing]")


def test_unchanged_governance_needs_no_approval(repo):
    assert not approval_findings(check(repo, approved()))


def test_relaxation_without_reviews_is_a_warning(repo):
    widen_purposes(repo)
    result = check(repo)
    [f] = approval_findings(result)
    assert f.rule == "governance-relaxed-unverified" and f.severity == Severity.WARNING
    assert "purposes added marketing" in f.message
    assert "reviews were not available" in f.message
    assert not result.fails(Severity.BREAKING)


def test_relaxation_without_approver_review_is_breaking(repo):
    repo.replace("contracts/support_tickets.yaml", '["@acme/privacy"]', '["@acme/privacy", "@dana"]')
    repo.commit("add an individual approver")
    repo.replace("contracts/support_tickets.yaml", "residency: [eu]", "residency: [eu, us]")
    result = check(repo, approved("someone-else", teams={"acme/privacy": ["carol"]}))
    [f] = approval_findings(result)
    assert f.rule == "governance-relaxed-unapproved"
    assert "residency added us" in f.message
    assert "`@acme/privacy`, `@dana`" in f.message
    assert result.fails(Severity.BREAKING)


def test_team_member_approval_passes(repo):
    widen_purposes(repo)
    result = check(repo, approved("Carol", teams={"@acme/privacy": ["carol", "erin"]}))
    [f] = approval_findings(result)
    assert f.rule == "governance-relaxed-approved" and f.severity == Severity.INFO
    assert "carol (@acme/privacy)" in f.message
    assert not result.fails(Severity.WARNING)


def test_unreadable_team_is_a_warning(repo):
    widen_purposes(repo)
    [f] = approval_findings(check(repo, approved("carol")))
    assert f.rule == "governance-relaxed-unverified"
    assert "members of `@acme/privacy` could not be read" in f.message


def test_approvers_come_from_the_base_branch(repo):
    # The PR adds its own author as an approver and widens the purposes in the same change.
    widen_purposes(repo)
    repo.replace("contracts/support_tickets.yaml", '["@acme/privacy"]', '["@acme/privacy", "@mallory"]')
    result = check(repo, approved("mallory", teams={"acme/privacy": ["carol"]}))
    [f] = approval_findings(result)
    assert f.rule == "governance-relaxed-unapproved"


def test_latest_review_wins():
    reviews = Reviews.from_data(
        [
            {"user": {"login": "carol"}, "state": "APPROVED"},
            {"user": {"login": "carol"}, "state": "COMMENTED"},
            {"user": {"login": "dana"}, "state": "APPROVED"},
            {"user": {"login": "dana"}, "state": "CHANGES_REQUESTED"},
            {"user": {"login": "erin"}, "state": "APPROVED"},
            {"user": {"login": "erin"}, "state": "DISMISSED"},
        ]
    )
    assert reviews.approved_by == {"carol"}
    assert check_approvers(["@Carol", "@dana"], reviews).approved_by == ["carol"]


@pytest.mark.parametrize(
    "old, new, expected",
    [
        ("allowedUses: [rag]", "allowedUses: [rag, finetune]", "allowedUses added finetune"),
        ("  allowedUses: [rag]                       # rag | finetune | eval | prompt\n", "", "allowedUses removed"),
        ("retention: {days: 365, erasure: true}", "retention: {days: 730, erasure: true}", "retention extended from 365 days to 730 days"),
        ("retention: {days: 365, erasure: true}", "retention: {days: 365, erasure: false}", "erasure no longer required"),
        ("legalBasis: legitimate-interest", "legalBasis: consent", "legalBasis changed"),
        ('approvers: ["@acme/privacy"]', "approvers: []", "approvers removed: @acme/privacy"),
        ("type: text,      classification: pii}", "type: text}", "`customer_email` no longer classified pii"),
    ],
)
def test_what_counts_as_relaxing(repo, old, new, expected):
    repo.replace("contracts/support_tickets.yaml", old, new)
    [f] = approval_findings(check(repo))
    assert expected in f.message


def test_tightening_is_not_relaxing(repo):
    repo.replace("contracts/support_tickets.yaml", "purposes: [support-search, agent-assist]", "purposes: [support-search]")
    repo.replace("contracts/support_tickets.yaml", "days: 365", "days: 90")
    assert not approval_findings(check(repo))


def test_deleting_a_governed_contract_needs_approval(repo):
    repo.delete("contracts/support_tickets.yaml")
    repo.replace("ai-systems.yaml", "inputs: [support-tickets, kb-articles]", "inputs: [kb-articles]")
    result = check(repo, approved())
    [f] = approval_findings(result)
    assert f.contract == "support-tickets" and "contract deleted" in f.message
    [removed] = [r for r in result.results if r.contract_id == "support-tickets"]
    assert f in removed.findings


def test_contract_without_approvers_warns(repo):
    widen_purposes(repo)
    repo.replace("contracts/kb_articles.yaml", "allowedUses: [rag, eval]", "allowedUses: [rag, eval, finetune]")
    found = {f.contract: f for f in approval_findings(check(repo, approved()))}
    assert "No `approvers` are declared" in found["kb-articles"].message


def test_policy_pack_relaxation(repo):
    repo.write("policies.yaml", repo.read("policies.yaml") + 'approvers: ["@dana"]\n')
    repo.commit("policy approvers")
    repo.replace("policies.yaml", "  - {classification: pii, uses: [finetune]}\n", "")
    repo.replace("policies.yaml", "providers: [openai, anthropic, local]", "providers: [openai, anthropic, local, cohere]")
    repo.replace("policies.yaml", "requireGovernance: true", "requireGovernance: false")
    result = check(repo, approved())
    [f] = approval_findings(result)
    assert f.rule == "governance-relaxed-unapproved" and f.contract is None and f.file == "policies.yaml"
    for part in ("requireGovernance turned off", "finetune no longer forbidden for pii", "cohere allowed for pii"):
        assert part in f.message
    [ok] = approval_findings(check(repo, approved("dana")))
    assert ok.rule == "governance-relaxed-approved"


def test_cli_reads_reviews(repo, tmp_path, capsys):
    widen_purposes(repo)
    reviews = tmp_path / "reviews.json"
    reviews.write_text(json.dumps({"reviews": [], "teams": {"acme/privacy": ["carol"]}}))
    code = main(["check", "--root", str(repo.root), "--base", "main", "--reviews", str(reviews)])
    assert code == 1
    assert "governance-relaxed-unapproved" in capsys.readouterr().out
    assert load_reviews(reviews).teams == {"acme/privacy": {"carol"}}
    bad = tmp_path / "bad.json"
    bad.write_text("{")
    assert main(["check", "--root", str(repo.root), "--base", "main", "--reviews", str(bad)]) == 2


def test_cli_lists_approvers(repo, capsys):
    repo.replace("contracts/support_tickets.yaml", '["@acme/privacy"]', '["@acme/privacy", "@zed"]')
    assert main(["approvers", "--root", str(repo.root), "--base", "main"]) == 0
    assert capsys.readouterr().out == "@acme/privacy\n"
    assert main(["approvers", "--root", str(repo.root)]) == 0
    assert capsys.readouterr().out == "@acme/privacy\n@zed\n"
