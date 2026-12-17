"""Schema: a column added to an existing table must reach a database that already exists.

create_all() only creates missing tables, so on the live database (created before the column existed) a new column
would be missing and every insert naming it would fail. _add_late_columns() adds it on the way in.
"""
import json

import pytest
from sqlalchemy import create_engine, inspect, text

def test_a_new_column_is_added_to_an_existing_table(tmp_path):
    from anchorline import db

    eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    db.md.create_all(eng)
    with eng.begin() as c:  # the database as it was before bar_at_reject existed
        c.execute(text("ALTER TABLE trades DROP COLUMN bar_at_reject"))
    assert "bar_at_reject" not in {c["name"] for c in inspect(eng).get_columns("trades")}

    db._add_late_columns(eng)
    assert "bar_at_reject" in {c["name"] for c in inspect(eng).get_columns("trades")}

    db._add_late_columns(eng)  # idempotent: a second call is a no-op, not an error
    assert "bar_at_reject" in {c["name"] for c in inspect(eng).get_columns("trades")}
