"""Wipe ALL pilot data (trades, news, emails, conditions, trust, costs) and recreate empty tables.

Use once, after the 10-11 Dec shakedown and before the real pilot, so graders see only pilot data.
    python scripts/reset_db.py --yes-delete-everything
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anchorline import db  # noqa: E402

if "--yes-delete-everything" not in sys.argv:
    print("Refusing: pass --yes-delete-everything to confirm. This cannot be undone.")
    sys.exit(1)
e = db.engine()
print("Database:", e.url.render_as_string(hide_password=True))
db.md.drop_all(e)
db.md.create_all(e)
print("All tables dropped and recreated empty.")
