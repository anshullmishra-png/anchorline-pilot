"""Run the golden scenarios through the real jobs with a simulated market, broker and AI.

    python scripts/simulate.py              # all scenarios, in parallel
    python scripts/simulate.py G03 G64      # just these
    python scripts/simulate.py --show G01   # print every trade, fill, email and event of one run

No network, keys, real database or email are used (see tests/golden/sim.py). A Markdown report is written to
evals/results/golden_report.md (git-ignored).
"""
from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests" / "golden"))
sys.path.insert(0, str(ROOT))

import sim  # noqa: E402


def _run(args):
    sc, defaults = args
    try:
        res = sim.run_scenario(sc, defaults)
    except Exception as e:  # a crash inside the build is a finding, not a runner failure
        import traceback
        return {"id": sc["id"], "crash": f"{e.__class__.__name__}: {e}\n{traceback.format_exc()[-2000:]}"}
    return {"id": sc["id"], "failures": res.failures, "seconds": round(res.seconds, 1),
            "trades": [{k: t[k] for k in ("ticker", "status", "stage", "exit_reason", "qty", "size_pct",
                                          "entry_fill_px", "exit_fill_px", "pnl_usd", "ret_pct", "reject_reason",
                                          "submitted_at", "exit_filled_at")} for t in res.trades],
            "news": [{k: n[k] for k in ("id", "status", "status_reason")} for n in res.news],
            "events": [{k: e[k] for k in ("at", "level", "kind", "message")} for e in res.events],
            "fills": [{**f, "at": sim.label(f["at"])} for f in res.fills],
            "mails": [m["subject"] for m in res.mails], "ai_calls": len(res.ai_calls),
            "final_equity": round(res.final_equity, 2)}


def verdict(sc, r) -> str:
    if "crash" in r:
        return "CRASH"
    gap = bool(sc.get("known_gap"))
    if r["failures"]:
        return "KNOWN GAP" if gap else "FAIL"
    return "GAP CLOSED" if gap else "PASS"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ids", nargs="*", help="scenario ids (default: all)")
    ap.add_argument("--show", action="store_true", help="print the full record of each run")
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()

    scenarios, defaults = sim.load_scenarios()
    if a.ids:
        want = {i.upper() for i in a.ids}
        scenarios = [s for s in scenarios if s["id"].upper() in want]
        if not scenarios:
            print(f"no scenario matches {a.ids}")
            return 2
    t0 = time.time()
    with ProcessPoolExecutor(max_workers=max(1, a.workers)) as ex:
        results = list(ex.map(_run, [(s, defaults) for s in scenarios]))

    by_cat: dict[str, list] = {}
    for sc, r in zip(scenarios, results):
        by_cat.setdefault(sc.get("category", "Other"), []).append((sc, r))
    counts: dict[str, int] = {}
    md = ["# Golden scenario report", ""]
    for cat, items in by_cat.items():
        print(f"\n{cat}")
        md += [f"## {cat}", "", "| | Scenario | Result | What happened |", "|---|---|---|---|"]
        for sc, r in items:
            v = verdict(sc, r)
            counts[v] = counts.get(v, 0) + 1
            happened = "; ".join(
                f"{t['ticker']} {t['status']}" + (f" ({t['exit_reason']}, ${t['pnl_usd']:+,.2f})" if t["status"] == "closed"
                                                  else f" at {t['stage']}" if t["stage"] else "")
                for t in r.get("trades", [])) or ("no trade" if "crash" not in r else "crashed")
            print(f"  {v:<10} {sc['id']}  {sc['title']}")
            print(f"             {happened}")
            for f in r.get("failures", []):
                print(f"             - {f}")
            if v in ("KNOWN GAP", "GAP CLOSED"):
                print(f"             gap: {sc['known_gap']}")
            if "crash" in r:
                print("             " + r["crash"].replace("\n", "\n             "))
            md.append(f"| {sc['id']} | {sc['title']} | **{v}** | {happened}"
                      + "".join(f"<br>- {f}" for f in r.get("failures", [])) + " |")
            if a.show:
                for k in ("trades", "fills", "news", "events", "mails"):
                    for x in r.get(k, []):
                        print(f"               {k[:-1]}: {x}")
        md.append("")
    total = sum(counts.values())
    summary = ", ".join(f"{n} {k.lower()}" for k, n in sorted(counts.items()))
    print(f"\n{total} scenarios in {time.time() - t0:.0f}s: {summary}")
    out = ROOT / "evals" / "results"
    out.mkdir(parents=True, exist_ok=True)
    md.insert(2, f"{total} scenarios: {summary}.\n")
    (out / "golden_report.md").write_text("\n".join(md), encoding="utf-8")
    print(f"report: {out / 'golden_report.md'}")
    return 1 if counts.get("FAIL") or counts.get("CRASH") else 0


if __name__ == "__main__":
    sys.exit(main())
