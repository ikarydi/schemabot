"""The optional rules-register link: business rules a migration can affect."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from schemabot.check import run_check
from schemabot.cli import main
from schemabot.findings import Severity
from schemabot.register import RegisterError, load_register
from schemabot.snapshot import GitRevision, WorkingTree

from .conftest import Repo, git

# An invented ticket shop. Nothing here comes from a real company.
SCHEMA = """
CREATE TABLE customers (id BIGINT PRIMARY KEY, band TEXT, country TEXT, note TEXT);
CREATE TABLE orders (id BIGINT PRIMARY KEY, customer_id BIGINT, seats INT, price NUMERIC(10,2), channel TEXT);
"""

CONTRACT = """
apiVersion: v3.0.0
kind: DataContract
id: orders
name: orders
source:
  type: postgres
  schemaFrom: migrations
  table: orders
schema:
  - name: orders
    properties:
      - {name: id, logicalType: integer, required: true}
"""

REGISTER = """
table:
  customers: {key: id}
  orders: {key: id}
field:
  band:
    label: Customer's price band
    lookup: customers.band
    match: {id: orders.customer_id}
decision:
  refund:
    rows: orders
    type: decimal
    rule: rules/refund.csv
    owner: Box office
"""

REFUND = "step,band,seats,effect,value\nbase,gold,,set,1\nbase,,>=10,set,0.5\nbase,,,set,0\n"


@pytest.fixture
def shop(tmp_path: Path) -> tuple[Repo, Path]:
    root = tmp_path / "shop"
    r = Repo(root)
    root.mkdir()
    r.write("migrations/001_init.sql", SCHEMA)
    r.write("contracts/orders.yaml", CONTRACT)
    git(root, "init", "-q", "-b", "main")
    r.commit("base")
    reg = tmp_path / "register"
    (reg / "rules").mkdir(parents=True)
    (reg / "register.yml").write_text(REGISTER)
    (reg / "rules" / "refund.csv").write_text(REFUND)
    return r, reg


def check(repo: Repo, register_dir: Path, **kw):
    reg = load_register(register_dir, kw.pop("model", None), strict=kw.pop("strict", False))
    return run_check(WorkingTree(repo.root), "contracts", GitRevision(repo.root, "main"), register=reg, **kw)


def rule_findings(result):
    return [f for f in result.findings if f.rule.startswith("rule-input-")]


def test_reads_are_the_rule_columns_fields_and_keys(shop):
    _, reg = shop
    register = load_register(reg)
    (rule,) = register.rules
    assert rule.name == "refund" and rule.owner == "Box office"
    assert rule.reads == {"orders": {"id", "seats", "customer_id"}, "customers": {"id", "band"}}


def test_dropping_a_column_a_rule_reads_blocks(shop):
    repo, reg = shop
    repo.write("migrations/002.sql", "ALTER TABLE orders DROP COLUMN seats;")
    result = check(repo, reg)
    (f,) = rule_findings(result)
    assert f.rule == "rule-input-removed" and f.severity == Severity.BREAKING
    assert f.decision == "refund" and f.owner == "Box office"
    assert "orders.seats" in f.message and f.file == "migrations/002.sql"
    assert result.fails(Severity.BREAKING)


def test_dropping_a_column_read_through_a_field_blocks(shop):
    repo, reg = shop
    repo.write("migrations/002.sql", "ALTER TABLE customers RENAME COLUMN band TO tier;")
    (f,) = rule_findings(check(repo, reg))
    assert f.rule == "rule-input-removed" and "customers.band" in f.message


def test_columns_no_rule_reads_are_ignored(shop):
    repo, reg = shop
    repo.write(
        "migrations/002.sql",
        "ALTER TABLE customers DROP COLUMN note;\nUPDATE orders SET channel = 'web';\n"
        "ALTER TABLE orders ADD COLUMN gift BOOLEAN;\nCREATE INDEX o_c ON orders (customer_id);\n"
        "ALTER TABLE orders ADD CONSTRAINT seats_pos CHECK (seats > 0);\nGRANT SELECT ON orders TO reporting;",
    )
    result = check(repo, reg)
    assert rule_findings(result) == []
    assert result.register["rules"] == 1


def test_a_type_change_warns(shop):
    repo, reg = shop
    repo.write("migrations/002.sql", "ALTER TABLE orders ALTER COLUMN seats TYPE BIGINT;")
    (f,) = rule_findings(check(repo, reg))
    assert f.rule == "rule-input-retyped" and f.severity == Severity.WARNING
    assert "Box office" in f.hint


def test_rewriting_rows_a_rule_reads_warns(shop):
    repo, reg = shop
    repo.write("migrations/002.sql", "UPDATE customers SET band = 'gold' WHERE country = 'NL';")
    (f,) = rule_findings(check(repo, reg))
    assert f.rule == "rule-input-rewritten" and "customers.band" in f.message


def test_deleting_rows_warns_for_every_rule_on_the_table(shop):
    repo, reg = shop
    repo.write("migrations/002.sql", "DELETE FROM orders WHERE seats = 0;")
    (f,) = rule_findings(check(repo, reg))
    assert f.rule == "rule-input-rewritten" and "deletes rows of" in f.message


def test_an_unchanged_migration_is_not_reported_again(shop):
    repo, reg = shop
    repo.write("migrations/002.sql", "UPDATE customers SET band = 'gold';")
    repo.commit("earlier pull request")
    assert rule_findings(check(repo, reg)) == []


def test_a_statement_it_cannot_follow_warns(shop):
    repo, reg = shop
    repo.write("migrations/002.sql", "DO $$ BEGIN PERFORM fix_bands(); END $$;")
    (f,) = rule_findings(check(repo, reg))
    assert f.rule == "rule-input-rewritten" and "cannot follow" in f.message


def test_strict_makes_every_finding_breaking(shop):
    repo, reg = shop
    repo.write("migrations/002.sql", "ALTER TABLE orders ALTER COLUMN seats TYPE BIGINT;")
    (f,) = rule_findings(check(repo, reg, strict=True))
    assert f.severity == Severity.BREAKING


def test_a_rule_file_it_cannot_read_covers_whole_tables(shop):
    repo, reg = shop
    (reg / "register.yml").write_text(REGISTER.replace("rules/refund.csv", "rules/refund.py"))
    (reg / "rules" / "refund.py").write_text("def rule(row): return 0\n")
    register = load_register(reg)
    assert register.rules[0].reads == {"orders": None, "customers": None}
    assert any("not a rule table" in w for w in register.warnings)
    repo.write("migrations/002.sql", "ALTER TABLE customers DROP COLUMN note;")
    (f,) = rule_findings(run_check(WorkingTree(repo.root), "contracts", GitRevision(repo.root, "main"), register=register))
    assert f.rule == "rule-input-removed"


def test_without_a_base_there_is_nothing_to_compare(shop):
    repo, reg = shop
    result = run_check(WorkingTree(repo.root), "contracts", register=load_register(reg))
    res = next(r for r in result.results if r.status == "register")
    assert res.findings == [] and "no base revision" in res.warnings[0]


def test_extra_migration_locations(shop):
    repo, reg = shop
    repo.write("contracts/orders.yaml", CONTRACT.replace("type: postgres", "type: pydantic").replace("schemaFrom: migrations", "schemaFrom: app/models.py\n  model: Order"))
    repo.write("db/001.sql", SCHEMA)
    repo.commit("move")
    repo.write("db/002.sql", "ALTER TABLE orders DROP COLUMN seats;")
    reg_ = load_register(reg)
    run = lambda m: run_check(WorkingTree(repo.root), "contracts", GitRevision(repo.root, "main"), register=reg_, migrations=m)
    assert rule_findings(run(None)) == []
    assert [f.rule for f in rule_findings(run(["db"]))] == ["rule-input-removed"]


def test_a_broken_register_is_an_error(tmp_path):
    with pytest.raises(RegisterError):
        load_register(tmp_path / "missing")
    (tmp_path / "register.yml").write_text("decision:\n  x: {rows: nowhere}\n")
    with pytest.raises(RegisterError, match="unknown table"):
        load_register(tmp_path)


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib")
def test_register_toml(tmp_path):
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules" / "r.csv").write_text("step,seats,effect,value\na,>1,set,1\n")
    (tmp_path / "register.toml").write_text(
        '[table.orders]\nkey = "id"\n\n[decision.r]\nrows = "orders"\nrule = "rules/r.csv"\nowner = "Ops"\n'
    )
    assert load_register(tmp_path).rules[0].reads == {"orders": {"id", "seats"}}


# ------------------------------------------------------------ semantic model

MODEL = """
cubes:
  - name: bookings
    sql_table: public.orders
    joins:
      - {name: members, relationship: many_to_one, sql: "{CUBE}.customer_id = {members}.id"}
    dimensions:
      - {name: id, sql: id, type: number, primary_key: true}
      - {name: amount, sql: "{seats} * {CUBE}.price", type: number}
      - {name: seats, sql: seats, type: number}
      - {name: member_band, sql: "{members.band}", type: string}
    measures:
      - {name: count, type: count}
  - name: members
    sql_table: customers
    dimensions:
      - {name: id, sql: id, type: number, primary_key: true}
      - {name: band, sql: "upper(band)", type: string}
"""

CUBE_REGISTER = """
table:
  bookings: {key: id}
decision:
  review:
    rows: bookings
    rule: rules/review.csv
    owner: Finance
"""


@pytest.fixture
def cube_register(tmp_path: Path) -> tuple[Path, Path]:
    reg, model = tmp_path / "cube-register", tmp_path / "model" / "cubes"
    (reg / "rules").mkdir(parents=True)
    model.mkdir(parents=True)
    (reg / "register.yml").write_text(CUBE_REGISTER)
    (reg / "rules" / "review.csv").write_text("step,amount,member_band,effect,value\nr,>=100,GOLD,set,true\n")
    (model / "bookings.yml").write_text(MODEL)
    return reg, model.parent


def test_cube_members_are_followed_to_columns(cube_register):
    reg, model = cube_register
    (rule,) = load_register(reg, model).rules
    assert rule.reads == {"public.orders": {"id", "seats", "price", "customer_id"}, "customers": {"id", "band"}}


def test_cube_column_behind_a_formula_is_caught(shop, cube_register):
    repo, _ = shop
    reg, model = cube_register
    repo.write("migrations/002.sql", "ALTER TABLE orders DROP COLUMN price;")
    (f,) = rule_findings(check(repo, reg, model=model))
    assert f.rule == "rule-input-removed" and "public.orders.price" in f.message and f.owner == "Finance"


def test_a_cube_built_from_a_query_covers_its_tables(tmp_path):
    reg, model = tmp_path / "r", tmp_path / "m"
    (reg / "rules").mkdir(parents=True)
    model.mkdir()
    (reg / "register.yml").write_text("table:\n  v: {key: id}\ndecision:\n  d: {rows: v, rule: rules/d.csv}\n")
    (reg / "rules" / "d.csv").write_text("step,x,effect,value\na,1,set,1\n")
    (model / "v.yml").write_text("cubes:\n  - name: v\n    sql: SELECT a.id, b.x FROM a JOIN b ON a.id = b.id\n")
    assert load_register(reg, model).rules[0].reads == {"a": None, "b": None}


# ------------------------------------------------------------------- CLI


def test_cli_register(shop, tmp_path, capsys):
    repo, reg = shop
    repo.write("migrations/002.sql", "ALTER TABLE orders DROP COLUMN seats;")
    out = tmp_path / "r.json"
    code = main(["check", "--root", str(repo.root), "--base", "main", "--register", str(reg), "--json", str(out)])
    assert code == 1
    report = json.loads(out.read_text())
    assert report["register"]["rules"] == 1 and len(report["register"]["sha256"]) == 64
    (entry,) = [c for c in report["contracts"] if c["status"] == "register"]
    assert entry["findings"][0]["decision"] == "refund" and entry["findings"][0]["owner"] == "Box office"
    assert "1 contract and 1 business rule checked" in capsys.readouterr().out


def test_cli_missing_register_is_a_setup_error(shop, tmp_path, capsys):
    repo, _ = shop
    assert main(["check", "--root", str(repo.root), "--register", str(tmp_path / "nope")]) == 2
    assert "not found" in capsys.readouterr().err


def test_without_a_register_nothing_changes(shop):
    repo, _ = shop
    repo.write("migrations/002.sql", "ALTER TABLE orders DROP COLUMN seats;")
    result = run_check(WorkingTree(repo.root), "contracts", GitRevision(repo.root, "main"))
    assert result.register is None and rule_findings(result) == []


def test_the_verdict_names_a_business_rule(shop):
    from schemabot.report import to_markdown

    repo, reg = shop
    repo.write("migrations/002.sql", "ALTER TABLE orders DROP COLUMN seats;")
    md = to_markdown(check(repo, reg))
    assert "this PR breaks a business rule." in md and "1 contract and 1 business rule checked" in md
