# Rules register

An optional input. When `--register` (or the Action's `register` input) names a
folder, `schemabot check --base ...` reports every business rule that reads a
column the pull request's SQL migrations remove, retype or rewrite. Without it,
SchemaBot behaves exactly as before.

SchemaBot only reads the folder. It never runs a rule, never writes to the
register and never decides whether a rule is approved: keep approvals where
your rules live.

## The folder

```
register/
  register.yml        # or register.toml (Python 3.11+)
  rules/discount.csv
  rules/pay.csv
```

`register.yml`, with an invented example:

```yaml
table:                       # tables the rules read, with their key
  lines: {key: id}
  accounts: {key: id}
  receipts: {key: id}
field:                       # values taken from other tables
  tier:
    lookup: accounts.tier
    match: {id: lines.sold_to}
  received:
    total: receipts.qty
    match: {order: lines.order}
decision:                    # the rules, each with the table it decides about
  discount:
    rows: lines
    rule: rules/discount.csv
    owner: Sales operations
```

Other sections (`term`, `claim` and so on) are allowed and ignored.

A rule file is a CSV table. Its header names the columns of the `rows` table
and the fields it tests; `step`, `effect` and `value` are control columns.
`[name]` anywhere in the file is a read too:

```
step,tier,qty,effect,value
base,A,,set,0.18
volume,,>=50,add,0.03
```

What a rule reads:

- the key of its `rows` table;
- every header column and `[name]` that is not a field, as a column of `rows`;
- for every field it uses: each `table.column` in the field's settings, the
  `match` columns on both sides, and the fields named in its `formula` or date
  bounds, followed in turn.

A rule file SchemaBot cannot read as such a table (a Python rule, another
format, a missing file) is taken to read every column of its `rows` table and
of every table its fields reach. Finding one read too many is safe; missing
one is not.

## Tables that are cubes

When the register's tables are cubes of a semantic-layer model, pass the model
folder with `--register-model` (Action: `register-model`). SchemaBot reads its
YAML files (`cubes:` with `sql_table`, `dimensions`, `measures` and `joins`) and
follows each member a rule reads to the physical columns behind it:

- `sql: zone` or `{CUBE}.zone`: the column `zone` of the cube's `sql_table`;
- `{weight}`: another member of the same cube, followed in turn;
- `{parcels.count}` or `sub_query` members: a member of another cube, plus the
  join between the two;
- `filters` count too; a `count` with no `sql` reads the primary key.

A cube defined by `sql:` instead of `sql_table`, and SQL SchemaBot cannot
parse, count as whole tables. JavaScript model files are not read (a note says
so). Model changes themselves are not compared: a change to a formula in the
model belongs to the register's own review.

## What is compared

The migrations are the SQL locations of the SQL contracts (`source.schemaFrom`)
plus any `--migrations PATH`. SchemaBot replays them at the base and at the
head, as it does for contracts, and reports:

| Finding | Severity | When |
|---|---|---|
| `rule-input-removed` | breaking | A column or table a rule reads exists at the base and not at the head (dropped or renamed). The rule can no longer run. |
| `rule-input-retyped` | warning | A column a rule reads has another type at the head. |
| `rule-input-rewritten` | warning | A migration file that is new or edited in the pull request runs `UPDATE` on a column a rule reads, or `DELETE`, `INSERT`, `MERGE` or `TRUNCATE` on a table it reads, or a statement SchemaBot cannot follow (a `DO` block, `COPY`, a procedure call). |

Adding a column, an index, a constraint or a grant is not reported.

`--register-strict` (Action: `register-strict: true`) makes every finding
breaking.

## Why most findings warn

A column a rule reads can change without changing any answer: a wider type, a
new row no past decision looked at, a fix that rewrites values to what they
already were. Blocking every such change makes the gate noisy, and a noisy
gate gets switched off. Only a removed column is certain to break the rule.

For the rest, the reliable check is to run the affected rules on a copy of the
data with the migration applied and compare their answers with the answers
before it. That needs a database and the data, which SchemaBot does not touch,
so the finding names the rules and their owners and leaves the run to a
pipeline step that has the data. Teams that cannot run that step can choose
`register-strict` and review every hit by hand.

## In the report

The findings are listed under **business rules**. Each carries `decision` (the
rule's name) and `owner` in the JSON report, and the report's `register` entry
holds the folder, the SHA-256 of the register and its rule files, and the
number of rules read, so a reviewer can tell which version was checked.
