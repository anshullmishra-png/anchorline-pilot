"""Lock the PAPER account to cash-only, long-only: margin multiplier 1, shorting disabled.

Run once per paper account (shakedown and pilot):  python scripts/setup_account.py
On Vercel:  POST /api/admin/lock-account  (Authorization: Bearer <CRON_SECRET>).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anchorline.selfcheck import lock_account  # noqa: E402

r = lock_account()
print("before:", r["before"])
print("after: ", r["after"])
print(f"account {r['account']} equity ${float(r['equity']):,.2f} buying power ${float(r['buying_power']):,.2f} "
      "(should now equal cash)")
