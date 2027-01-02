# SchemaBot

**Data contracts for RAG and ingestion pipelines, checked on every pull request.**

SchemaBot is a GitHub Action and CLI. It reads a small YAML contract for each
source your retrieval pipeline reads, and blocks a pull request that would:

- **leak across tenants**, by dropping or renaming a column the retriever filters on;
- **put personal data in a vector index**, by sending a PII field to the embedder;
- **silently invalidate your vectors**, by changing the embedding model, dimension,
  chunking or the set of embedded fields without a re-index.

It also catches the classic contract breaks (missing fields, type changes, a
required field becoming nullable) and flags new columns that look like personal
data.

With an AI systems manifest it also governs **what data feeds which AI system**:
a pull request fails when a system uses data for a purpose or a use (RAG,
fine-tuning, evaluation) that the data's contract does not allow, sends it to a
model provider or region the contract or policy does not allow, or when code
embeds data or starts a fine-tuning job that no declared AI system accounts for.

Everything runs inside your own CI. No data, credentials or code leave the
runner, and there is no SchemaBot server.

## Quick start

1. Add a contract next to your pipeline code, e.g. `contracts/support_tickets.yaml`:

   ```yaml
   apiVersion: v3.0.0
   kind: DataContract
   id: support-tickets
   owner: support-platform
   source:
     type: postgres
     schemaFrom: migrations/          # replayed in file-name order
     table: public.support_tickets
   schema:
     - {name: id,             type: uuid,      required: true, primaryKey: true}
     - {name: tenant_id,      type: uuid,      required: true}
     - {name: subject,        type: text,      required: true}
     - {name: body,           type: text,      required: true}
     - {name: customer_email, type: text,      classification: pii}
     - {name: updated_at,     type: timestamp, required: true}
   rag:
     embed: [subject, body]           # only these may be embedded
     neverEmbed: [customer_email]     # fails the PR if it reaches the embedder
     filterKeys: [tenant_id]          # the retriever must filter on these
     code: [ingest/tickets.py]        # where to look for embed calls
     index:
       model: text-embedding-3-small
       dimension: 1536
       chunking: {strategy: recursive, size: 800, overlap: 100}
   ```

2. Add the workflow, `.github/workflows/schemabot.yml`:

   ```yaml
   name: SchemaBot
   on: pull_request
   permissions:
     contents: read
     pull-requests: write   # for the PR comment
   jobs:
     contracts:
       runs-on: ubuntu-latest
       steps:
         - uses: actions/checkout@v5
           with:
             fetch-depth: 0
         - uses: ikarydi/schemabot@main
   ```

3. Open a pull request. SchemaBot posts one comment, updates it on every push,
   and fails the check when a contract breaks.

A full working example lives in [`examples/rag-demo`](examples/rag-demo).

## What a report looks like

> 🛑 **Blocking:** this PR breaks a data contract.
>
> | | Rule | Finding | Where |
> |---|---|---|---|
> | 🛑 | `filter-key-missing` | `tenant_id` is a retriever filter key but no longer exists in `public.support_tickets`. Retrieval would stop filtering by it and could return another tenant's documents.<br>↳ Looks like a rename to `org_id`; update the contract and every consumer together. | `migrations/003_org.sql` |
> | 🛑 | `never-embed-violation` | `customer_email` reaches the embedder via `Document`, but the contract says it must never be embedded. | `ingest/tickets.py:15` |
> | 🔁 | `index-changed` | Index settings changed (dimension: 1536 → 3072; model: 'text-embedding-3-small' → 'text-embedding-3-large'). | `contracts/support_tickets.yaml` |
> | ⚠️ | `possible-pii` | New column `phone_number` looks like personal data and is not classified in the contract. | `migrations/003_org.sql` |

## Contract reference

| Key | Meaning |
|---|---|
| `id` | Unique contract id; used to match the contract between base and head. |
| `owner` | Team that owns the source (free text). |
| `source.type` | `postgres` / `sql` (migrations or a schema file) or `pydantic` (a model class). |
| `source.schemaFrom` | A directory of `.sql` migrations (replayed in file-name order, so zero-pad them), a single `.sql` file, or a `.py` file / directory for Pydantic. |
| `source.table` / `source.model` | The table (`schema.table` or `table`) or the model class name. |
| `source.dialect` | sqlglot dialect for SQL sources. Default `postgres`. |
| `schema[]` | Fields: `name`, `type`, `required`, `primaryKey`, `classification` (`pii`, `secret`, `phi`, `pci`, `restricted`, `sensitive` are protected from embedding), `description`. |
| `rag.embed` | Fields that may be chunked and embedded. |
| `rag.neverEmbed` | Fields that must never reach an embedder (sensitive classifications are added automatically). |
| `rag.filterKeys` | Fields the retriever filters on for tenant or access isolation. |
| `rag.code` | Python files or directories to scan for embed calls. |
| `rag.embedQuery` | The SQL that feeds the embedder, when the code is too dynamic to trace. |
| `rag.index` | `model`, `dimension`, `chunking` (any keys). Any change requires a re-index. `table` names the pgvector table that holds the vectors, when its name does not say so. |

Types are normalized, so `text`, `varchar(255)`, `str` and `string` all match.

## AI data governance

Governance is opt-in: it runs when the project has an `ai-systems.yaml`.

1. Add a `governance` block to the contracts whose data AI systems use:

   ```yaml
   governance:
     owner: support-platform
     purposes: [support-search, agent-assist]   # what AI systems may use it for
     allowedUses: [rag]                         # rag | finetune | eval | prompt
     legalBasis: legitimate-interest
     residency: [eu]                            # regions or zones (eu, us, ...)
     allowedProviders: [openai, anthropic]      # optional
     retention: {days: 365, erasure: true}
     deletion: ingest/tickets.py:delete_ticket
     approvers: ["@acme/privacy"]
   ```

2. List every AI system the repository builds in `ai-systems.yaml`:

   ```yaml
   apiVersion: v1
   kind: AISystems
   systems:
     - id: support-copilot
       use: rag                       # rag | finetune | eval | prompt
       purpose: agent-assist
       inputs: [support-tickets, kb-articles]   # contract ids
       code: [ingest/]
       providers:
         - {name: openai, role: embedding, model: text-embedding-3-small, region: eu}
       riskClass: limited             # minimal | limited | high | unacceptable
   ```

3. Optionally add rules for every contract in `policies.yaml`:

   ```yaml
   apiVersion: v1
   kind: PolicyPack
   requireGovernance: true            # every contract that feeds AI needs a governance block
   forbiddenUses:
     - {classification: pii, uses: [finetune]}
     - {classification: phi, uses: [finetune, eval]}
   allowedProviders:                  # where fields of a classification may be sent
     - {classification: pii, providers: [openai, anthropic, local]}
   ```

SchemaBot also scans each system's code (its `code` paths and the `rag.code` of
its inputs) for model provider clients (OpenAI, Azure OpenAI, Anthropic,
Bedrock, Vertex, Cohere, Voyage, Mistral, Google, Hugging Face, and local
models), reads `region`/`region_name`/`location` and `model` when they are
string literals, and finds fine-tuning calls (`fine_tuning.jobs.create`,
`Trainer`, `SFTTrainer`). Regions are matched by zone, so `eu-west-1`,
`europe-west4` and `westeurope` all satisfy `residency: [eu]`. Local models are
exempt from residency.

`schemabot lineage` prints the resulting graph (contracts → AI systems →
providers) as text, JSON or a Mermaid flowchart.

### Erasure and retention

When a contract has `retention: {erasure: true}` and a `rag` block, its
`deletion` must name the function that erases a record
(`path/to/file.py:function` or `path/to/file.py:Class.method`), and that
function must reach a vector store delete. SchemaBot reads the function with
`ast` and follows the calls it makes: helpers in the same module, methods of the
same class, and functions imported from other files in the repository. It
accepts:

- vector store and framework deletes: `.delete(ids=...)`, `.adelete(...)`,
  `.delete_by_id(...)`, `.delete_many(...)`, `.delete_ref_doc(...)`,
  `.delete_nodes(...)`, `.delete_vectors(...)` and similar, on Pinecone,
  Qdrant, Weaviate, Chroma, Milvus, LangChain and LlamaIndex stores (a plain
  `.delete()` counts when the receiver is named like a store or index, or gets
  `ids=`, `filter=`, `where=` and similar arguments);
- pgvector: a `DELETE FROM` on a table whose name contains `embedding`,
  `vector` or `chunk`, on the table set in `rag.index.table`, or on the source
  table itself when it has a `vector` column.

```python
def delete_ticket(conn, vector_store, ticket_id):
    conn.execute("DELETE FROM public.support_tickets WHERE id = %s", (ticket_id,))
    vector_store.delete(ids=[str(ticket_id)])   # without this line the PR is blocked
```

This is a static check: it shows that the code path exists, not that it ran.
A deletion declared without `erasure: true` is checked the same way.
Shortening `retention.days` (or adding a limit) is a re-index finding, because
vectors older than the new limit must be purged.

### Approvals

A pull request that relaxes governance needs an approving review from one of
the contract's `approvers` (users such as `@dana`, or teams such as
`@acme/privacy`). The approvers are read from the base branch, so a pull request
cannot approve itself by editing the list. Relaxing means any of:

- adding to `purposes`, `allowedUses`, `allowedProviders` or `residency`, or
  emptying one of them (an empty list allows anything);
- a longer `retention.days` or no limit, `erasure: true` turned off, or the
  `deletion` path removed;
- a changed `legalBasis`, removed `approvers`, or a sensitive field that loses
  its classification;
- deleting a contract that has a `governance` block;
- in `policies.yaml` (which can declare its own `approvers`): turning off
  `requireGovernance`, removing a forbidden use, or allowing more providers.

In the Action, SchemaBot reads the pull request's reviews (the job needs
`pull-requests: read`). With an approval from an approver the change is noted
(`governance-relaxed-approved`); without one the check fails
(`governance-relaxed-unapproved`). The default `GITHUB_TOKEN` cannot read team
membership, so team approvers fall back to a warning
(`governance-relaxed-unverified`) unless you pass an `approvals-token` with
`read:org`. Run the workflow on reviews too, so an approval re-runs the check:

```yaml
on:
  pull_request:
  pull_request_review:
    types: [submitted, dismissed]
```

On the command line, pass the reviews with `--reviews reviews.json` (GitHub's
list of reviews, or `{"reviews": [...], "teams": {"acme/privacy": ["dana"]}}`);
without it a relaxation is a warning.

Use `--systems` and `--policies` (or the Action inputs of the same name) for
other file paths.

### One policy pack for the whole org

Keep the org's rules in one repository and point every workflow at it. The org
pack is enforced on top of each repository's own `policies.yaml`, so a team can
add rules but cannot drop the org's. It lives outside the pull request, so a
finding it raises on code that has not changed counts as pre-existing and does
not block unrelated work.

```yaml
      - uses: ikarydi/schemabot@main
        with:
          org-policies: acme/schemabot-policies/policies.yaml@main
          org-policies-token: ${{ secrets.SCHEMABOT_POLICIES_TOKEN }}  # read access to that repo
```

On the command line: `schemabot check --org-policies path/to/policies.yaml`. A
pack that is missing or invalid is a setup error (exit code `2`), never a
silent pass.

### Runtime erasure test

`erasure-path-missing` shows that the declared deletion *calls* a vector store
delete. `schemabot erasure-test` shows that it *works*, against a real store:

1. It runs your seed command with a fresh canary id, so the canary goes through
   your own ingestion and lands in the store with your own metadata.
2. It counts the canary's entries in the store. There must be at least one, or
   the test proves nothing.
3. It runs your delete command with the same id: your erasure path.
4. It counts again. Anything left fails the test (exit code `1`).

```bash
pip install "schemabot[erasure]"
DATABASE_URL=... schemabot erasure-test --contract support-tickets --store pgvector \
  --seed-cmd "python scripts/seed_canary.py {id}" --delete-cmd "python scripts/erase.py {id}"
```

SchemaBot only reads the store. Seeding and deleting are your commands, run
without a shell. `--store pgvector` counts `cmetadata->>'<key>'` in
`langchain_pg_embedding` by default (`--table`, `--metadata-column` or
`--count-sql` change that); `--store qdrant --url ... --collection ...` uses a
payload filter. The key defaults to the contract's `primaryKey` field. Run it
against staging first. If a test fails, the canary stays in the store and the
output names it. A ready-made workflow is in
[`examples/workflows/schemabot-erasure.yml`](examples/workflows/schemabot-erasure.yml).

## AI data inventory and evidence pack

`schemabot inventory` writes the AI data inventory: every AI system with its
use, purpose, risk class and providers, and every dataset with its sensitive
fields, embedded fields, purposes, legal basis, residency, retention and
whether its deletion reaches the vector store. Use `--format markdown` (the
default), `json` or `csv` (one row per system and dataset, ready for a record
of processing).

`schemabot evidence --out evidence/` writes an evidence pack for an EU AI Act
or GDPR review: the inventory, every rule's result at this revision, each
change to a contract, `ai-systems.yaml` or `policies.yaml` with its pull request
and approvers, the findings at the last ten release tags, and a table of the
provisions it gives evidence for and what it does not cover. It is evidence
for a review, not a statement of compliance.

SchemaBot makes no network calls, so approvals in the history come from review
files you fetch first. In a workflow:

```yaml
      - uses: actions/checkout@v5
        with:
          fetch-depth: 0                 # the history is the record
      - run: pip install git+https://github.com/ikarydi/schemabot
      - env:
          GH_TOKEN: ${{ github.token }}
        run: |
          mkdir -p reviews
          for pr in $(schemabot evidence --list-prs); do
            gh api --paginate "repos/${{ github.repository }}/pulls/$pr/reviews" | jq -s 'add' > "reviews/$pr.json"
          done
          schemabot evidence --reviews-dir reviews --out evidence
      - uses: actions/upload-artifact@v4
        with:
          name: ai-data-evidence
          path: evidence/
```

## Business rules a change can break

Contracts say what shape the data has. They do not say what the data is used
for. If your team keeps its business rules in a **rules register** (a folder of
files that names each rule, its owner and the tables and columns it reads),
point SchemaBot at it and it also names the rules a pull request's migrations
can affect:

```yaml
      - uses: ikarydi/schemabot@main
        with:
          register: acme/business-rules/register@main   # or a folder in this repo
          register-token: ${{ secrets.SCHEMABOT_REGISTER_TOKEN }}
```

| Rule | Severity | When |
|---|---|---|
| `rule-input-removed` | 🛑 breaking | A migration drops or renames a column or table a rule reads, so the rule can no longer run. |
| `rule-input-retyped` | ⚠️ warning | A column a rule reads changes type. |
| `rule-input-rewritten` | ⚠️ warning | A new or edited migration updates, deletes or inserts rows a rule reads, or runs a statement SchemaBot cannot follow. |

Each finding names the rule and its owner. A type change or a data fix often
leaves every answer the same, so those warn: run the rule on a copy of the data
with the change applied and compare before merging. `register-strict: true`
makes them breaking instead, which blocks more harmless changes but lets none
through unreviewed. SchemaBot only reads the register; it never runs a rule,
and without `register` nothing changes. The format, and how cubes of a semantic
layer are followed to their columns, are in
[docs/rules-register.md](docs/rules-register.md).

## Rules

| Severity | Rule | When |
|---|---|---|
| 🛑 breaking | `filter-key-missing` | A filter key no longer exists in the source. |
| 🛑 breaking | `never-embed-violation` | A never-embed or sensitive field reaches an embedder. |
| 🛑 breaking | `field-missing` | A contract field no longer exists in the source. |
| 🛑 breaking | `type-mismatch` | The source type differs from the contract. |
| 🛑 breaking | `nullability-mismatch` | A required field is nullable in the source. |
| 🛑 breaking | `source-missing` | The table or model was not found. |
| 🛑 breaking | `pii-in-embed-scope` | A sensitive field is listed in `rag.embed`. |
| 🛑 breaking | `filter-key-removed` | A filter key was removed from the contract. |
| 🛑 breaking | `contract-type-changed` | The contract changed a field's type. |
| 🛑 breaking | `contract-guarantee-relaxed` | The contract made a required field optional. |
| 🛑 breaking | `embed-query-star` | `rag.embedQuery` selects `*` while never-embed fields exist. |
| 🛑 breaking | `contract-invalid` | A contract file does not parse or validate. |
| 🛑 breaking | `purpose-not-allowed` | An AI system uses a contract for a purpose the contract does not list. |
| 🛑 breaking | `use-not-allowed` | An AI system's use (RAG, fine-tuning, ...) is not in the contract's `allowedUses`, or the policy pack forbids it for a field's classification. |
| 🛑 breaking | `undeclared-ai-system` | A contract feeds an embedder, but no AI system lists it as an input. |
| 🛑 breaking | `provider-not-allowed` | An AI system sends a contract's data to a provider outside the contract's `allowedProviders`, or the policy's allow-list for a field's classification. |
| 🛑 breaking | `residency-violation` | A provider region (declared or in code) is outside the contract's `residency`. |
| 🛑 breaking | `undeclared-training` | Code starts a fine-tuning job that no `use: finetune` AI system covers. |
| 🛑 breaking | `governance-relaxed-unapproved` | Governance was relaxed and none of the base branch's `approvers` approved the pull request. |
| 🛑 breaking | `erasure-path-missing` | A contract requires erasure and feeds an index, but declares no `deletion`, or the declared function does not exist or never deletes from a vector store. |
| 🛑 breaking | `ai-input-missing` | An AI system lists an input that is not a contract id. |
| 🛑 breaking | `manifest-invalid` | `ai-systems.yaml` or `policies.yaml` does not parse or validate. |
| 🔁 re-index | `index-changed` | Embedding model, dimension or chunking changed. |
| 🔁 re-index | `embed-scope-changed` | The set of embedded fields changed. |
| 🔁 re-index | `embedded-type-changed` | An embedded field changed type. |
| 🔁 re-index | `retention-shortened` | `retention.days` got shorter or was added, so older vectors must be purged. |
| ⚠️ warning | `embed-scope-exceeded` | Code embeds a field that is not in `rag.embed`. |
| ⚠️ warning | `possible-pii` | A new column looks like personal data and is not classified. |
| ⚠️ warning | `never-embed-relaxed` | A field lost its never-embed protection. |
| ⚠️ warning | `contract-field-removed` / `contract-removed` | A field or a whole contract was removed. |
| ⚠️ warning | `column-removed` / `column-type-changed` | An undeclared column was dropped or retyped. |
| ⚠️ warning | `no-filter-keys` / `embed-scope-undeclared` | The `rag` block is missing filter keys or the embed list. |
| ⚠️ warning | `governance-missing` | A contract that feeds an AI system holds sensitive fields (or the policy pack requires governance) but has no `governance` block. |
| ⚠️ warning | `risk-class-missing` | An AI system declares no `riskClass`. |
| ⚠️ warning | `provider-undeclared` | Code calls a provider the AI system does not declare. |
| ⚠️ warning | `region-undeclared` | A contract has `residency`, but a provider it reaches has no known region. |
| ⚠️ warning | `governance-relaxed-unverified` | Governance was relaxed, but no approvers are declared, the reviews were not available, or an approver team's members could not be read. |
| ⚠️ warning | `erasure-in-training` | An AI system fine-tunes on a contract that requires erasure; a trained model cannot forget a record. |
| 🛑 breaking / ⚠️ warning | `rule-input-removed` / `rule-input-retyped`, `rule-input-rewritten` | With a rules register: a migration removes, retypes or rewrites something a business rule reads. |
| ⚠️ warning | `provider-changed` | An AI system's declared providers, models or regions changed. |
| ℹ️ info | `field-undeclared` / `contract-added` / `ai-system-added` | New column not in the contract; new contract; new AI system. |
| ℹ️ info | `governance-relaxed-approved` | Governance was relaxed with an approver's review (the finding names them). |

Problems that already exist on the base branch are reported as pre-existing and
never fail the check, so adopting SchemaBot on an imperfect codebase does not
block unrelated pull requests.

## Action inputs

| Input | Default | |
|---|---|---|
| `root` | `.` | Project root inside the repo. |
| `contracts` | `contracts` | Contract directory, relative to `root`. |
| `systems` | `ai-systems.yaml` | AI systems manifest, relative to `root`. Governance runs when it exists. |
| `policies` | `policies.yaml` | Org policy pack, relative to `root`. |
| `base` | PR base commit | Revision to compare with. |
| `fail-on` | `breaking` | `breaking`, `reindex`, `warning`, `info` or `never`. |
| `comment` | `true` | Post a sticky PR comment. |
| `explain` | `false` | Add an AI-written summary (needs `anthropic-api-key`). |
| `anthropic-api-key` | | Used only when `explain` is true. |
| `model` | `claude-opus-5-5` | Claude model for the summary. |
| `sarif-file` | | Also write SARIF for code scanning annotations. |
| `approvals` | `true` | Read the PR's reviews to verify approval of relaxed governance. |
| `approvals-token` | `github-token` | Token that can read approver team members (`read:org`). |
| `org-policies` | | Org-wide policy pack as `owner/repo/path.yaml[@ref]`, enforced on top of `policies`. |
| `org-policies-token` | `github-token` | Token that can read the org policy repository. |
| `register` | | Rules register folder, relative to `root` or as `owner/repo/path[@ref]`. Empty turns the business-rule check off. |
| `register-model` | | Semantic-layer model folder (YAML cubes), when the register's tables are cubes. |
| `register-strict` | `false` | Make every business-rule finding breaking. |
| `register-token` | `github-token` | Token that can read a register in another repository. |
| `migrations` | | Extra SQL migration locations, relative to `root`, separated by spaces. |
| `upload-report` | `true` | Upload the JSON report as the `schemabot-report` workflow artifact (kept 7 days, stays in GitHub). |

Outputs: `exit-code`, `report` (Markdown) and `json-report`.

To annotate the diff, write SARIF and upload it:

```yaml
      - uses: ikarydi/schemabot@main
        with:
          sarif-file: schemabot.sarif
      - uses: github/codeql-action/upload-sarif@v3
        if: always()
        with:
          sarif_file: schemabot.sarif
```

## CLI

```bash
pip install git+https://github.com/ikarydi/schemabot
schemabot validate                       # contracts vs. the working tree
schemabot check --base origin/main       # what this branch changes
schemabot check --base origin/main --format markdown --fail-on reindex
schemabot check --base origin/main --register ../rules-register   # business rules a migration can break
schemabot lineage --format mermaid       # which data feeds which AI system and provider
schemabot inventory --format csv         # the AI data inventory
schemabot evidence --out evidence/       # EU AI Act + GDPR evidence pack
schemabot erasure-test --contract support-tickets --store pgvector \
  --seed-cmd "python seed.py {id}" --delete-cmd "python erase.py {id}"   # runtime erasure test
```

Exit codes: `0` passed, `1` a finding at or above `--fail-on`, `2` usage or setup error.

## The optional AI summary

With `explain: true` (or `--explain`), SchemaBot asks Claude to explain the
findings in plain English and to suggest a contract patch where one would help.
The rule engine has already decided pass or fail at that point; the summary
never changes the result, and if the API call fails the check carries on
without it. Install with `pip install "schemabot[llm]"` and set
`ANTHROPIC_API_KEY`.

## How it works

1. **Extract** the source's shape at the base and head revisions: SQL
   migrations are replayed with [sqlglot](https://github.com/tobymao/sqlglot);
   Pydantic models are read with `ast`. User code is never imported.
2. **Scan** the ingestion code for embed calls (`embed_documents`,
   `embeddings.create`, `add_texts`, `Document(page_content=...)`, ...) and
   trace which fields flow into them, through local variables, helper
   functions and functions that pass their parameters on to an embedder.
3. **Apply rules** to the contract at base and head, the two schemas and the
   scan result.
4. **Report** as a PR comment, job summary, JSON or SARIF.

See [docs/architecture.md](docs/architecture.md) for the design decisions.

### Known limits

- The embed-scope scan is static and covers common patterns. Code that builds
  field names dynamically is invisible to it; declare `rag.embedQuery` instead.
- SQL sources are read from migrations in the repo, not from a live database.
- GitHub only for now.

## Licence

Apache 2.0. See [LICENSE](LICENSE).
