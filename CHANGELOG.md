# Changelog

SchemaBot follows [semantic versioning](https://semver.org). The contract
format, `ai-systems.yaml`, `policies.yaml` and the Action inputs are its public
API.

## 0.4.0 (unreleased)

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
