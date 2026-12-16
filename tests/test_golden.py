"""Golden scenarios: a scripted market week replayed through the real jobs (see tests/golden/sim.py).

One test per scenario in tests/golden/scenarios.json. A scenario marked known_gap describes the correct behaviour
that today's build does not have yet: it is expected to fail (xfail, strict), so fixing the gap makes the test
"unexpectedly pass" until the known_gap note is removed. For a readable report run: python scripts/simulate.py
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent / "golden"))

import sim  # noqa: E402

SCENARIOS, DEFAULTS = sim.load_scenarios()


def _param(sc):
    marks = [pytest.mark.xfail(reason=sc["known_gap"], strict=True)] if sc.get("known_gap") else []
    return pytest.param(sc, id=f"{sc['id']}-{sc['title'][:40]}", marks=marks)


@pytest.mark.parametrize("sc", [_param(s) for s in SCENARIOS])
def test_golden_scenario(sc):
    res = sim.run_scenario(sc, DEFAULTS)
    assert not res.failures, f"{sc['id']} {sc['title']}:\n  " + "\n  ".join(res.failures)


def test_scenario_ids_are_unique():
    ids = [s["id"] for s in SCENARIOS]
    assert len(ids) == len(set(ids))


def test_simulator_cannot_reach_the_network():
    import httpx

    s = sim.Simulation({"id": "net", "market": {}, "news": []})
    s._isolate()
    try:
        s._patch()
        with pytest.raises(sim.NetworkBlocked):
            httpx.Client()
        from anchorline import llm
        with pytest.raises(sim.NetworkBlocked):
            llm.client()
    finally:
        s.p.undo()
