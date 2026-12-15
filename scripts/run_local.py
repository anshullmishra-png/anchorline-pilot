"""Run the scheduler loop locally (shakedown, or fallback if the cloud trigger fails).

    python scripts/run_local.py            # loop forever: fast every 120 s, think every 180 s
    python scripts/run_local.py fast       # one fast tick
    python scripts/run_local.py think      # one think tick
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anchorline.jobs import fast_tick, think_tick  # noqa: E402


def show(name, res):
    print(time.strftime("%H:%M:%S"), name, json.dumps(res, default=str)[:800], flush=True)


if len(sys.argv) > 1:
    show(sys.argv[1], fast_tick() if sys.argv[1] == "fast" else think_tick())
    sys.exit(0)

last_fast = last_think = 0.0
while True:
    now = time.time()
    if now - last_fast >= 120:
        show("fast", fast_tick())
        last_fast = now
    if now - last_think >= 180:
        show("think", think_tick())
        last_think = now
    time.sleep(5)
