# Changelog

SchemaBot follows [semantic versioning](https://semver.org). The contract
format, `ai-systems.yaml`, `policies.yaml` and the Action inputs are its public
API.

## 0.7.0 (unreleased)

The runtime erasure test, and business rules a change can break.

### Added

- Optional rules register: `schemabot check --register DIR` (Action input
  `register`, a folder or `owner/repo/path[@ref]`) reads a folder of business
  rules (`register.yml` or `register.toml`, rule tables as CSV) and reports the
  rules that read a column the pull request's migrations remove
  (`rule-input-removed`, breaking), retype (`rule-input-retyped`, warning) or
  rewrite (`rule-input-rewritten`, warning). `--register-model` follows cubes of
  a semantic-layer model to their columns; `--register-strict` makes every
  finding breaking; `--migrations` adds SQL locations. See
  [docs/rules-register.md](docs/rules-register.md). An unreadable register exits
  with code 2.
- Action inputs `register`, `register-model`, `register-strict`,
  `register-token` and `migrations`.
- Findings may carry `decision` and `owner`; the JSON report has `register`
  (folder, SHA-256, number of rules, or null).

- `schemabot erasure-test`: seeds a canary through the team's own seed command,
  checks it reached the vector store, runs the team's delete command and checks
  nothing is left. Stores: pgvector (`psycopg`, `pip install
  "schemabot[erasure]"`) and Qdrant (HTTP). Exit codes: 0 passed, 1 the
  deletion left entries behind, 2 the test could not run. `--json` writes the
  result for the SchemaBot App's history.
- `examples/workflows/schemabot-erasure.yml`, a `workflow_dispatch` workflow
  the App can trigger on a schedule.
- `erasure` extra.

### Upgrading

No changes are needed. Without `register`, checks and reports are unchanged
apart from the new `register: null` in the JSON report.

## 0.6.0 (2026-12-15)

Hosted App groundwork: an org-wide policy pack and a report the App can read.

### Added

- `schemabot check` and `validate` take `--org-policies PATH` (or
  `$SCHEMABOT_ORG_POLICIES`): an org-wide policy pack enforced on top of the
  repository's `policies.yaml`. It applies to the base and the head alike, so
  its findings on unchanged code are pre-existing. A missing or invalid pack
  exits with code 2.
- Action inputs `org-policies` (`owner/repo/path.yaml[@ref]`) and
  `org-policies-token`.
- Action input `upload-report` (default `true`): the JSON report is uploaded as
  the workflow artifact `schemabot-report`. Nothing is sent outside GitHub. The
  SchemaBot GitHub App, when installed, reads the artifact to keep history
  across repositories.
- Action output `json-report`.
- The JSON report has `head` and `orgPolicies` (the pack's label and SHA-256,
  or null).

### Upgrading

No changes are needed. Runs now upload a small `schemabot-report` artifact; set
`upload-report: false` to turn that off. When the same job runs the Action more
than once, set `upload-report: false` on all but one run, since artifact names
must be unique within a workflow run.

## 0.5.0 (2026-12-15)

AI data governance, phase 4: approvals, the AI data inventory and the evidence
pack.

### Added

- `governance-relaxed-unapproved` (breaking), `governance-relaxed-unverified`
  (warning) and `governance-relaxed-approved` (info): a pull request that widens
  purposes, uses, providers or residency, extends retention, drops erasure or
  the deletion path, changes the legal basis, removes approvers, declassifies a
  sensitive field, deletes a governed contract or weakens `policies.yaml` needs
  an approving review from the approvers declared on the base branch.
- `policies.yaml` accepts `approvers`.
- `schemabot check --reviews PATH`: the pull request's reviews, as GitHub returns
  them or with approver team members.
- `schemabot inventory` (Markdown, JSON, CSV).
- `schemabot evidence --out DIR`: inventory, findings, change history with pull
  requests and approvers (`--reviews-dir`), findings at recent release tags,
  and a mapping to EU AI Act and GDPR provisions. It is evidence for a review,
  not a statement of compliance.
- `schemabot approvers`: the declared approvers, used by the Action.
- Action inputs `approvals` (default `true`) and `approvals-token`.

### Upgrading

No changes are needed. The Action now reads pull request reviews, which needs
`pull-requests: read` (the default token has it unless the workflow narrows
`permissions`). If it cannot read them, relaxed governance is a warning, as on
the command line. Add `pull_request_review` to the workflow's triggers so an
approval re-runs the check. Set `approvals: false` to turn the review lookup off.

## 0.4.0 (2026-12-15)

AI data governance, phase 3: erasure and retention.

### Added

- `erasure-path-missing` (breaking): a contract with `retention.erasure: true`
  and a `rag` block must declare `governance.deletion`, and that function must
  reach a vector store delete. SchemaBot follows the function through module
  helpers, methods of the same class and imports from other files in the
  repository. A declared `deletion` is checked even without `erasure: true`.
- `retention-shortened` (re-index): `retention.days` got shorter or was added,
  so vectors older than the new limit must be purged.
- `erasure-in-training` (warning): an AI system fine-tunes on data that must
  honour erasure.
- `rag.index.table` (optional): the pgvector table that holds the vectors, for
  when its name does not contain `embedding`, `vector` or `chunk`.

### Upgrading

No contract changes are needed. Contracts that already declared
`retention.erasure: true` or a `deletion` are now checked. If the declared
function does not exist or does not delete vectors, the finding shows up as
pre-existing and does not fail pull requests, but it stays in every report
until the deletion reaches the vector store.

## 0.3.0 (2026-10-26)

AI data governance, phase 2: model provider and region detection in pipeline
code, the lineage graph and `schemabot lineage`, and the rules
`provider-not-allowed`, `residency-violation`, `undeclared-training`,
`provider-undeclared`, `region-undeclared` and `provider-changed`.

## 0.2.0 (2026-10-26)

AI data governance, phase 1: the contract `governance` block, `ai-systems.yaml`,
`policies.yaml`, and the rules `purpose-not-allowed`, `use-not-allowed`,
`undeclared-ai-system`, `governance-missing`, `risk-class-missing`,
`ai-input-missing`, `manifest-invalid` and `ai-system-added`.

## 0.1.0 (2026-10-25)

First release: RAG data contracts checked on every pull request, as a GitHub
Action and CLI.
