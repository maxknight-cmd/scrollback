"""docs/ARCHITECTURE.md's data model section stays in step with infra/schema.sql.

The diagram is drawn by hand, so these checks catch the usual drift: a table
added to the schema but not drawn or described, and a table or column in the
diagram that was renamed or dropped.
"""
import re
from pathlib import Path

ROOT = Path(__file__).parent.parent
SCHEMA = (ROOT / "infra" / "schema.sql").read_text()
DOC = (ROOT / "docs" / "ARCHITECTURE.md").read_text()

_NOT_COLUMNS = {"PRIMARY", "UNIQUE", "CHECK", "CONSTRAINT", "FOREIGN", "EXCLUDE"}


def _schema_columns() -> dict[str, set[str]]:
    sql = re.sub(r"--[^\n]*", "", SCHEMA)
    tables: dict[str, set[str]] = {}
    for name, body in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", sql, re.S):
        tables[name] = {m.group(1) for m in re.finditer(r"^\s+(\w+)\s+\w", body, re.M)
                        if m.group(1).upper() not in _NOT_COLUMNS}
    for table, col in re.findall(r"ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS\s+(\w+)", sql):
        tables[table].add(col)
    for table, col in re.findall(r"ALTER TABLE (\w+) DROP COLUMN IF EXISTS\s+(\w+)", sql):
        tables[table].discard(col)
    return tables


def _section() -> str:
    m = re.search(r"^## \d+\. Data model\n(.*?)(?=^## |\Z)", DOC, re.M | re.S)
    assert m, "ARCHITECTURE.md has no '## N. Data model' section"
    return m.group(1)


def _diagram(section: str) -> tuple[dict[str, set[str]], set[str]]:
    m = re.search(r"```mermaid\nerDiagram\n(.*?)```", section, re.S)
    assert m, "the data model section has no erDiagram"
    body = m.group(1)
    boxes: dict[str, set[str]] = {}
    for name, attrs in re.findall(r"^    (\w+) \{\n(.*?)^    \}", body, re.M | re.S):
        boxes[name] = set(re.findall(r"^        \w+ (\w+)", attrs, re.M))
    linked = set()
    for a, b in re.findall(r"^    (\w+) \S+ (\w+) :", body, re.M):
        linked |= {a, b}
    return boxes, linked


def test_schema_parses():
    tables = _schema_columns()
    assert {"messages", "episodes", "guild_config"} <= set(tables)
    assert {"episode_id", "forwarded", "content"} <= tables["messages"]      # ALTERed in, and created
    assert "embedding" not in tables["derivation_cache"]                      # dropped


def test_every_table_is_drawn_or_described_as_unused():
    section = _section()
    boxes, _ = _diagram(section)
    tables = set(_schema_columns())
    unused = {t for bullet in section.split("\n- ") if "not yet used" in bullet
              for t in re.findall(r"\*\*(\w+)\*\*", bullet)}
    assert not tables - set(boxes) - unused, "add these tables to the diagram in ARCHITECTURE.md"
    described = set(re.findall(r"\*\*(\w+)\*\*", section))
    assert not tables - described, "describe these tables in ARCHITECTURE.md's data model section"


def test_diagram_matches_the_schema():
    boxes, linked = _diagram(_section())
    tables = _schema_columns()
    assert not set(boxes) - set(tables), "the diagram draws tables the schema doesn't have"
    assert not linked - set(boxes), "relationships name tables without a box"
    wrong = {f"{t}.{c}" for t, cols in boxes.items() for c in cols - tables.get(t, set())}
    assert not wrong, f"the diagram shows columns the schema doesn't have: {sorted(wrong)}"
