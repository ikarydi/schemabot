"""Run every contract through the rule engine for one pull request."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .contract import Contract, ContractError, load_contracts
from .extract import TableSchema, extract
from .findings import CheckResult, ContractResult, Finding, Severity
from .governance import Manifest, PolicyPack, load_manifest, load_policies
from .lineage import Lineage, build_lineage
from .approvals import Reviews
from .erasure import trace_deletion
from .rules import (
    RULES,
    approvals,
    conformance,
    drift,
    embed_scope,
    erasure,
    evolution,
    governance,
    policy,
    providers,
    systems_evolution,
    vector_tables,
)
from .scan import QueryScan, scan_code, scan_query
from .snapshot import Snapshot

if TYPE_CHECKING:
    from .register import Register


def _schema(snapshot: Snapshot, contract: Contract, warnings: list[str]) -> TableSchema | None:
    extraction = extract(snapshot, contract.source)
    warnings.extend(extraction.warnings)
    return extraction.schema


def _embed_findings(
    snapshot: Snapshot, contract: Contract, schema: TableSchema | None, warnings: list[str]
) -> list[Finding]:
    rag = contract.rag
    if rag is None or not (rag.code or rag.embed_query):
        return []
    known = set(contract.field_names) | (set(schema.columns) if schema else set())
    refs = []
    if rag.code:
        refs, scan_warnings = scan_code(snapshot, rag.code, known)
        warnings.extend(scan_warnings)
    query: QueryScan | None = None
    if rag.embed_query:
        query = scan_query(rag.embed_query, contract.source.dialect)
        if query.error:
            warnings.append(f"{contract.path}: {query.error}")
            query = None
    return embed_scope(contract, refs, query)


def _state_findings(
    snapshot: Snapshot, contract: Contract, previous: TableSchema | None, warnings: list[str]
) -> tuple[TableSchema | None, list[Finding]]:
    """Findings that describe one snapshot on its own (not the change between two)."""
    schema = _schema(snapshot, contract, warnings)
    findings = conformance(contract, schema, previous) + policy(contract)
    findings += _embed_findings(snapshot, contract, schema, warnings)
    findings += _erasure_findings(snapshot, contract, schema)
    return schema, findings


def _erasure_findings(snapshot: Snapshot, contract: Contract, schema: TableSchema | None) -> list[Finding]:
    gov = contract.governance
    if contract.rag is None or gov is None:
        return []
    trace = trace_deletion(snapshot, gov.deletion, vector_tables(contract, schema)) if gov.deletion else None
    return erasure(contract, trace)


def _governance(
    snapshot: Snapshot,
    contracts: list[Contract],
    systems: str,
    policies: str,
    org_pack: PolicyPack | None = None,
) -> tuple[Manifest | None, PolicyPack | None, Lineage | None, list[Finding]]:
    """Load the manifest and policy pack and run the governance rules over them.

    The org pack, when given, is enforced on top of the repository's own pack.
    The returned pack is the repository's, which is what pull requests can relax.
    """
    errors: list[Finding] = []
    manifest = pack = None
    try:
        manifest = load_manifest(snapshot, systems)
    except ContractError as exc:
        errors.append(_manifest_invalid(exc))
    try:
        pack = load_policies(snapshot, policies)
    except ContractError as exc:
        errors.append(_manifest_invalid(exc))
    lineage: Lineage | None = build_lineage(snapshot, contracts, manifest) if manifest else None
    findings = errors + governance(contracts, manifest, pack) + providers(lineage, contracts, pack)
    if org_pack is not None:
        seen = {f.key() for f in findings}
        for f in governance(contracts, manifest, org_pack) + providers(lineage, contracts, org_pack):
            if f.key() not in seen:
                seen.add(f.key())
                findings.append(f)
    return manifest, pack, lineage, findings


def _manifest_invalid(err: ContractError) -> Finding:
    return Finding(
        rule="manifest-invalid",
        severity=RULES["manifest-invalid"].severity,
        message=err.message,
        file=err.path,
    )


def run_check(
    head: Snapshot,
    contracts_dir: str,
    base: Snapshot | None = None,
    systems: str = "ai-systems.yaml",
    policies: str = "policies.yaml",
    reviews: Reviews | None = None,
    org_policies: PolicyPack | None = None,
    register: "Register | None" = None,
    migrations: list[str] | None = None,
) -> CheckResult:
    """Check every contract in ``contracts_dir`` at ``head``, against ``base`` when given.

    With a base, findings that already existed on the base branch are marked
    pre-existing: they are reported but never fail the check, so an old problem
    does not block every unrelated pull request.

    ``systems`` and ``policies`` are the AI systems manifest and the policy
    pack, relative to the root; the governance rules run when the manifest exists.
    ``reviews`` are the pull request's reviews, used to verify that relaxed
    governance was approved; without them a relaxation is only a warning.
    ``org_policies`` is the org-wide pack (see ``load_org_policies``), enforced
    in addition to ``policies``. It lives outside the pull request, so it is
    applied to the base and the head alike.
    ``register`` is a rules register (see ``register.load_register``): with a
    base, the business rules that read a column the migrations remove, retype
    or rewrite are reported. ``migrations`` adds SQL locations to the ones the
    contracts name.
    """
    result = CheckResult(base_label=base.label if base else None, head_label=head.label)
    if org_policies is not None:
        result.org_policies = {"path": org_policies.path, "sha256": org_policies.sha256}
    head_contracts, errors = load_contracts(head, contracts_dir)
    base_contracts: dict[str, Contract] = {}
    if base is not None:
        loaded, _ = load_contracts(base, contracts_dir)
        base_contracts = {c.id: c for c in loaded}
    by_id: dict[str, ContractResult] = {}

    for err in errors:
        result.results.append(
            ContractResult(
                contract_id=err.path,
                contract_path=err.path,
                status="invalid",
                findings=[
                    Finding(
                        rule="contract-invalid",
                        severity=RULES["contract-invalid"].severity,
                        message=err.message,
                        file=err.path,
                    )
                ],
            )
        )

    for contract in head_contracts:
        old = base_contracts.get(contract.id)
        res = ContractResult(contract_id=contract.id, contract_path=contract.path)
        if base is None:
            res.status = "checked"
        elif old is None:
            res.status = "new"
        elif old.model_dump(by_alias=True) != contract.model_dump(by_alias=True):
            res.status = "changed"

        base_schema: TableSchema | None = None
        baseline: set[tuple] = set()
        if base is not None:
            base_warnings: list[str] = []
            ref = old or contract
            base_schema, base_findings = _state_findings(base, ref, None, base_warnings)
            baseline = {f.key() for f in base_findings}

        head_schema, findings = _state_findings(head, contract, base_schema, res.warnings)
        findings += drift(contract, head_schema, base_schema)
        if base is not None:
            findings += evolution(old, contract)
            for f in findings:
                if f.key() in baseline:
                    f.preexisting = True
        res.findings = findings
        result.results.append(res)
        by_id[contract.id] = res

    for cid, old in base_contracts.items():
        if any(c.id == cid for c in head_contracts):
            continue
        by_id[cid] = ContractResult(
            contract_id=cid,
            contract_path=old.path,
            status="removed",
            findings=[
                Finding(
                    rule="contract-removed",
                    severity=RULES["contract-removed"].severity,
                    message=f"Contract `{cid}` was deleted; its source is no longer checked.",
                    contract=cid,
                    file=old.path,
                )
            ],
        )
        result.results.append(by_id[cid])

    head_manifest, head_pack, lineage, gov_findings = _governance(head, head_contracts, systems, policies, org_policies)
    if base is not None:
        base_manifest, base_pack, _, base_gov = _governance(base, list(base_contracts.values()), systems, policies, org_policies)
        gov_findings += systems_evolution(base_manifest, head_manifest)
        baseline = {f.key() for f in base_gov}
        for f in gov_findings:
            if f.key() in baseline:
                f.preexisting = True
        # Changes between base and head, so never pre-existing.
        gov_findings += approvals(list(base_contracts.values()), head_contracts, base_pack, head_pack, reviews)
    systems_result = ContractResult(contract_id=systems, contract_path=systems, status="systems")
    for f in gov_findings:
        target = by_id.get(f.contract or "")
        (target or systems_result).findings.append(f)
    if lineage is not None:
        systems_result.warnings.extend(lineage.warnings)
    if systems_result.findings or systems_result.warnings:
        result.results.append(systems_result)

    if register is not None:
        result.results.append(_register_result(register, head, base, head_contracts, base_contracts, migrations))
        result.register = {"path": register.path, "sha256": register.sha256, "rules": len(register.rules)}

    for res in result.results:
        res.findings.sort(key=lambda f: (-f.severity, f.rule, f.field or "", f.system or ""))
    return result


def _register_result(
    register: "Register",
    head: Snapshot,
    base: Snapshot | None,
    head_contracts: list[Contract],
    base_contracts: dict[str, Contract],
    migrations: list[str] | None,
) -> ContractResult:
    """Business rules that read something this pull request's migrations change."""
    from .register import impact, schema_changes

    res = ContractResult(contract_id="business rules", contract_path=register.path, status="register")
    res.warnings.extend(register.warnings)
    sql = [c for c in [*head_contracts, *base_contracts.values()] if c.source.type in ("postgres", "sql")]
    locations = list(dict.fromkeys([*(c.source.schema_from for c in sql), *(migrations or [])]))
    dialect = sql[0].source.dialect if sql else "postgres"
    if base is None:
        res.warnings.append("no base revision, so no change to compare the business rules with")
    elif not locations:
        res.warnings.append("no SQL migrations to compare: no contract has a SQL source and --migrations was not given")
    else:
        changes, notes = schema_changes(base, head, locations, dialect)
        res.warnings.extend(notes)
        res.findings = impact(register, changes)
    return res


__all__ = ["run_check", "Severity"]
