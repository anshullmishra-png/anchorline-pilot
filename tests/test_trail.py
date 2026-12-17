from anchorline import views


def _t(**kw):
    base = {"id": "T1", "ticker": "ABC", "headline": "h", "source_name": "fiscal.ai", "published_at": "2026-12-17T14:00:00Z",
            "created_at": "2026-12-17T14:05:00Z", "status": "rejected", "stage": None}
    base.update(kw)
    return base


def test_rejected_at_score_marks_stop_and_greys_the_rest():
    steps = views.trail(_t(stage="score", score_total=58, reject_reason="score 58 below minimum 65"), 65)
    states = [s["state"] for s in steps]
    assert states[:3] == ["done"] * 3 and states[3] == "stop" and set(states[4:]) == {"off"}
    assert "58" in steps[3]["detail"] and steps[3]["tag"] == "AI"


def test_bought_and_sold_is_all_done_with_tags_in_order():
    steps = views.trail(_t(status="closed", stage="executed", score_total=80, submitted_at="2026-12-17T14:06:00Z",
                           entry_filled_at="2026-12-17T14:07:00Z", entry_fill_px=10.0, qty=5,
                           exit_filled_at="2026-12-18T15:00:00Z", exit_fill_px=10.8, exit_reason="take_profit", ret_pct=8.0), 65)
    assert all(s["state"] == "done" for s in steps)
    assert [s["tag"] for s in steps] == ["SOURCE", "AI", "CODE", "AI", "CODE", "AI", "CODE", "BROKER", "BROKER"]
    assert "take profit" in steps[-1]["detail"]


def test_open_position_waits_on_the_sale():
    steps = views.trail(_t(status="open", entry_filled_at="2026-12-17T14:07:00Z", submitted_at="2026-12-17T14:06:00Z",
                           exit_deadline="2026-12-21"), 65)
    assert steps[-1]["state"] == "next" and "2026-12-21" in steps[-1]["detail"]


def test_pick_trail_prefers_latest_bought():
    g = {"trades": [_t(id="a", score_total=70, created_at="2026-12-17T15:00:00Z"),
                    _t(id="b", entry_filled_at="2026-12-17T14:00:00Z")]}
    assert views.pick_trail(g)["id"] == "b"
    assert views.pick_trail({"trades": []}) is None


def test_christmas_is_not_a_session():
    from datetime import date
    from anchorline.timeutil import weekday_sessions
    s = weekday_sessions(date(2026, 12, 16), date(2026, 12, 31))
    assert date(2026, 12, 25) not in s and len(s) == 11


def test_superseded_idea_shows_its_steps_and_its_rerun():
    from anchorline import db
    db.use_engine("sqlite:///:memory:")
    old = dict(id="T-OLD", news_id="n1", ticker="JBL", status="superseded", stage="score", score_total=72,
               published_at="2026-12-16T12:33:00Z", created_at="2026-12-16T14:00:00Z",
               reject_reason="score 72 was below the bar at the time; re-checked under today's bar of 70")
    db.try_insert(db.trades, old)
    db.try_insert(db.trades, dict(id="T-NEW", news_id="n1", ticker="JBL", status="rejected", stage="precheck",
                                  created_at="2026-12-16T16:20:00Z", reject_reason="move +14.57% outside [-2, 12]"))
    steps = views.trail(old, 65)
    assert [s["state"] for s in steps][:4] == ["done", "done", "done", "stop"] and len(steps) == 9
    assert "T-NEW" in steps[3]["detail"] and "precheck" in steps[3]["detail"]
    assert views.decision(old)[0] == "Re-checked"
