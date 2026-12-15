"""Command line: ``schemabot check``, ``validate``, ``lineage``, ``inventory``, ``evidence`` and ``approvers``.

Exit codes: 0 passed, 1 a finding at or above ``--fail-on``, 2 usage or setup error.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__
from .check import run_check
from .contract import load_contracts
from .findings import Severity
from .report import to_json, to_markdown, to_sarif, to_text
from .snapshot import GitRevision, SnapshotError, WorkingTree, git_toplevel


def _threshold(value: str) -> Severity | None:
    if value.lower() == "never":
        return None
    try:
        return Severity.parse(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _write(path: str | None, content: str) -> None:
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _prefix(root: Path) -> tuple[Path | None, str]:
    top = git_toplevel(root)
    if top is None:
        return None, ""
    rel = root.resolve().relative_to(top).as_posix()
    return top, "" if rel == "." else rel


def _org_pack(args: argparse.Namespace):
    """The org-wide policy pack from --org-policies; raises ContractError when it cannot be read."""
    if not getattr(args, "org_policies", None):
        return None
    from .governance import load_org_policies

    return load_org_policies(args.org_policies)


def cmd_check(args: argparse.Namespace) -> int:
    from .contract import ContractError

    try:
        org_pack = _org_pack(args)
    except ContractError as exc:
        print(f"schemabot: {exc}", file=sys.stderr)
        return 2
    root = Path(args.root)
    head = WorkingTree(root)
    if not head.is_dir(args.contracts):
        print(f"schemabot: contracts directory {args.contracts!r} not found under {root}", file=sys.stderr)
        return 2
    top, prefix = _prefix(root)
    base = None
    if args.base:
        if top is None:
            print("schemabot: --base needs a git repository", file=sys.stderr)
            return 2
        try:
            base = GitRevision(top, args.base, prefix)
        except SnapshotError as exc:
            print(f"schemabot: {exc}", file=sys.stderr)
            return 2

    reviews = None
    if args.reviews:
        from .approvals import load_reviews

        try:
            reviews = load_reviews(args.reviews)
        except ValueError as exc:
            print(f"schemabot: {exc}", file=sys.stderr)
            return 2
    result = run_check(head, args.contracts, base, args.systems, args.policies, reviews, org_pack)

    if args.explain:
        from .explain import explain

        contracts = {c.id: c for c in load_contracts(head, args.contracts)[0]}
        summary, error = explain(result, contracts, args.model)
        result.explanation = summary
        if error:
            print(f"schemabot: {error}", file=sys.stderr)

    threshold = args.fail_on
    renderers = {
        "text": lambda: to_text(result, threshold),
        "markdown": lambda: to_markdown(result, threshold),
        "json": lambda: to_json(result, threshold),
        "sarif": lambda: to_sarif(result, prefix),
    }
    sys.stdout.write(renderers[args.format]())
    _write(args.markdown, to_markdown(result, threshold))
    _write(args.json, to_json(result, threshold))
    _write(args.sarif, to_sarif(result, prefix))
    return 1 if result.fails(threshold) else 0


def cmd_validate(args: argparse.Namespace) -> int:
    from .contract import ContractError

    try:
        org_pack = _org_pack(args)
    except ContractError as exc:
        print(f"schemabot: {exc}", file=sys.stderr)
        return 2
    root = Path(args.root)
    head = WorkingTree(root)
    if not head.is_dir(args.contracts):
        print(f"schemabot: contracts directory {args.contracts!r} not found under {root}", file=sys.stderr)
        return 2
    result = run_check(head, args.contracts, None, args.systems, args.policies, org_policies=org_pack)
    sys.stdout.write(to_text(result, args.fail_on))
    return 1 if result.fails(args.fail_on) else 0


def cmd_lineage(args: argparse.Namespace) -> int:
    from . import lineage as lin
    from .contract import ContractError
    from .governance import load_manifest

    root = Path(args.root)
    head = WorkingTree(root)
    contracts, _ = load_contracts(head, args.contracts)
    try:
        manifest = load_manifest(head, args.systems)
    except ContractError as exc:
        print(f"schemabot: {exc}", file=sys.stderr)
        return 2
    if manifest is None:
        print(f"schemabot: no AI systems manifest at {args.systems}", file=sys.stderr)
        return 2
    graph = lin.build_lineage(head, contracts, manifest)
    render = {"text": lin.to_text, "json": lin.to_json, "mermaid": lin.to_mermaid}[args.format]
    sys.stdout.write(render(graph))
    return 0


def cmd_inventory(args: argparse.Namespace) -> int:
    from . import inventory as inv
    from .contract import ContractError
    from .governance import load_manifest

    root = Path(args.root)
    head = WorkingTree(root)
    if not head.is_dir(args.contracts):
        print(f"schemabot: contracts directory {args.contracts!r} not found under {root}", file=sys.stderr)
        return 2
    contracts, _ = load_contracts(head, args.contracts)
    try:
        manifest = load_manifest(head, args.systems)
    except ContractError as exc:
        print(f"schemabot: {exc}", file=sys.stderr)
        return 2
    data = inv.build_inventory(head, contracts, manifest)
    render = {"markdown": inv.to_markdown, "json": inv.to_json, "csv": inv.to_csv}[args.format]
    text = render(data)
    if args.output:
        _write(args.output, text)
    else:
        sys.stdout.write(text)
    return 0


def cmd_evidence(args: argparse.Namespace) -> int:
    from .evidence import build_evidence, governed_files, history, write_evidence

    root = Path(args.root)
    head = WorkingTree(root)
    if not head.is_dir(args.contracts):
        print(f"schemabot: contracts directory {args.contracts!r} not found under {root}", file=sys.stderr)
        return 2
    if args.list_prs:
        top, prefix = _prefix(root)
        if top is None:
            return 0
        try:
            changes = history(top, prefix, governed_files(head, args.contracts, args.systems, args.policies))
        except SnapshotError:
            return 0
        for n in sorted({c.pull_request for c in changes if c.pull_request}):
            print(n)
        return 0
    if not args.out:
        print("schemabot: evidence needs --out DIR (or --list-prs)", file=sys.stderr)
        return 2
    ev = build_evidence(root, args.contracts, args.systems, args.policies, args.reviews_dir, args.releases)
    for path in write_evidence(ev, args.out):
        print(path)
    return 0


def cmd_approvers(args: argparse.Namespace) -> int:
    """Print every approver the contracts and policy pack declare, one per line (for the Action)."""
    from .contract import ContractError
    from .governance import load_policies

    root = Path(args.root)
    snap = WorkingTree(root)
    if args.base:
        top, prefix = _prefix(root)
        if top is None:
            print("schemabot: --base needs a git repository", file=sys.stderr)
            return 2
        try:
            snap = GitRevision(top, args.base, prefix)
        except SnapshotError as exc:
            print(f"schemabot: {exc}", file=sys.stderr)
            return 2
    names: set[str] = set()
    for c in load_contracts(snap, args.contracts)[0]:
        if c.governance:
            names.update(c.governance.approvers)
    try:
        pack = load_policies(snap, args.policies)
    except ContractError:
        pack = None
    if pack:
        names.update(pack.approvers)
    for name in sorted(names):
        print(name)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="schemabot",
        description="Data contracts for RAG and ingestion pipelines, checked on every pull request.",
    )
    parser.add_argument("--version", action="version", version=f"schemabot {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=".", help="project root; contract paths are relative to it (default: .)")
    common.add_argument(
        "--contracts",
        default=os.environ.get("SCHEMABOT_CONTRACTS", "contracts"),
        help="directory of contract YAML files, relative to --root (default: contracts)",
    )
    common.add_argument(
        "--systems",
        default=os.environ.get("SCHEMABOT_SYSTEMS", "ai-systems.yaml"),
        help="AI systems manifest, relative to --root; governance rules run when it exists (default: ai-systems.yaml)",
    )
    common.add_argument(
        "--policies",
        default=os.environ.get("SCHEMABOT_POLICIES", "policies.yaml"),
        help="org policy pack, relative to --root (default: policies.yaml)",
    )
    common.add_argument(
        "--fail-on",
        type=_threshold,
        default=Severity.BREAKING,
        metavar="LEVEL",
        help="fail at this severity or worse: breaking (default), reindex, warning, info, never",
    )

    check = sub.add_parser(
        "check",
        parents=[common],
        help="check contracts against the working tree, and against a base revision when given",
    )
    check.add_argument("--base", help="git revision to compare with, e.g. origin/main")
    check.add_argument("--format", choices=["text", "markdown", "json", "sarif"], default="text")
    check.add_argument("--markdown", metavar="PATH", help="also write the PR comment Markdown here")
    check.add_argument("--json", metavar="PATH", help="also write the JSON report here")
    check.add_argument("--sarif", metavar="PATH", help="also write a SARIF report here")
    check.add_argument("--explain", action="store_true", help="add an AI-written summary (needs schemabot[llm])")
    check.add_argument(
        "--reviews",
        metavar="PATH",
        help="pull request reviews as JSON (GitHub's reviews list, or {\"reviews\": [...], \"teams\": {...}}); "
        "used to verify that relaxed governance was approved",
    )
    check.add_argument("--model", help="Claude model for --explain (default: $SCHEMABOT_MODEL or claude-opus-5-5)")
    check.set_defaults(func=cmd_check)

    validate = sub.add_parser("validate", parents=[common], help="check contracts and sources at the working tree only")
    validate.set_defaults(func=cmd_validate)

    for p in (check, validate):
        p.add_argument(
            "--org-policies",
            metavar="PATH",
            default=os.environ.get("SCHEMABOT_ORG_POLICIES") or None,
            help="org-wide policy pack file, enforced in addition to --policies; "
            "an error if it is missing or invalid (default: $SCHEMABOT_ORG_POLICIES)",
        )

    lineage = sub.add_parser(
        "lineage", parents=[common], help="print which sources feed which AI systems and providers"
    )
    lineage.add_argument("--format", choices=["text", "json", "mermaid"], default="text")
    lineage.set_defaults(func=cmd_lineage)

    inventory = sub.add_parser("inventory", parents=[common], help="write the AI data inventory")
    inventory.add_argument("--format", choices=["markdown", "json", "csv"], default="markdown")
    inventory.add_argument("--output", "-o", metavar="PATH", help="write to this file instead of stdout")
    inventory.set_defaults(func=cmd_inventory)

    evidence = sub.add_parser(
        "evidence", parents=[common], help="write an EU AI Act and GDPR evidence pack for this revision"
    )
    evidence.add_argument("--out", metavar="DIR", help="directory to write the pack to")
    evidence.add_argument(
        "--reviews-dir",
        metavar="DIR",
        help="directory of <pr-number>.json review files, to show who approved each change",
    )
    evidence.add_argument("--releases", type=int, default=10, metavar="N", help="report findings at the last N tags (default: 10)")
    evidence.add_argument("--list-prs", action="store_true", help="print the pull requests whose reviews the pack needs, and exit")
    evidence.set_defaults(func=cmd_evidence)

    approvers = sub.add_parser("approvers", parents=[common], help="print the declared governance approvers")
    approvers.add_argument("--base", help="read them at this git revision instead of the working tree")
    approvers.set_defaults(func=cmd_approvers)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
