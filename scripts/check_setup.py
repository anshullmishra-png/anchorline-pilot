"""Check every connection the pilot needs, without placing orders or sending mail (unless --send-test).

Usage:  python scripts/check_setup.py [--send-test]
On Vercel the same checks run at  GET /api/admin/check  (Authorization: Bearer <CRON_SECRET>).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anchorline.selfcheck import run_checks  # noqa: E402

r = run_checks(send_test="--send-test" in sys.argv)
print("Anchorline pilot - setup check")
for c in r["checks"]:
    print(f"  {'OK  ' if c['ok'] else 'FAIL'} {c['name']}: {c['detail']}")
print("\nOther settings:", r["settings"])
print("ALL GOOD" if r["all_ok"] else "Some checks failed - fix them before the shakedown.")
