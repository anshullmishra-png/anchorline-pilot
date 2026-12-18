"""FastAPI app: three dashboard views + secured cron endpoints + health."""
from __future__ import annotations

import hmac
import json
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from .settings import settings
from .timeutil import ET, IST, fmt_both, fmt_et, now_utc, parse_iso

BASE = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE / "templates"))
from jinja2 import Undefined  # noqa: E402


def _nz(x):
    return None if x is None or isinstance(x, Undefined) else x


from . import weekly as _weekly  # noqa: E402
from .risk import risk_floor  # noqa: E402

templates.env.globals["off_list_extra"] = _weekly.OFF_LIST_EXTRA_SCORE
templates.env.globals["risk_floor"] = risk_floor
templates.env.filters["money"] = lambda x: "—" if _nz(x) is None else f"${x:,.2f}"
templates.env.filters["pct"] = lambda x: "—" if _nz(x) is None else f"{x:+.2f}%"
templates.env.filters["et"] = lambda s: fmt_et(parse_iso(s)) if isinstance(s, str) else fmt_et(s)
templates.env.filters["both"] = lambda s: fmt_both(parse_iso(s)) if isinstance(s, str) else fmt_both(s)
def _tojson_safe(x):
    """JSON for use inside <script>: not HTML-escaped, but safe against </script> breakouts."""
    from markupsafe import Markup

    s = json.dumps(x, default=str).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return Markup(s)


templates.env.filters["tojson_safe"] = _tojson_safe


def _dt(x):
    return parse_iso(x) if isinstance(x, str) else x


def _ago(x) -> str:
    dt = _dt(x)
    if not dt:
        return "never"
    s = (now_utc() - dt).total_seconds()
    if s < 90:
        return f"{max(int(s), 0)}s ago"
    if s < 5400:
        return f"{int(s // 60)}m ago"
    if s < 172800:
        return f"{s / 3600:.1f}h ago"
    return f"{int(s // 86400)}d ago"


templates.env.filters["ago"] = _ago
templates.env.filters["hm"] = lambda x: _dt(x).astimezone(ET).strftime("%H:%M") if _dt(x) else "—"
templates.env.filters["dhm"] = lambda x: _dt(x).astimezone(ET).strftime("%d %b %H:%M") if _dt(x) else "—"
templates.env.filters["ist"] = lambda x: _dt(x).astimezone(IST).strftime("%H:%M IST") if _dt(x) else "—"
templates.env.filters["usd0"] = lambda x: "—" if _nz(x) is None else f"${x:,.0f}"
templates.env.filters["spnl"] = lambda x: "—" if _nz(x) is None else (f"+${x:,.2f}" if x >= 0 else f"−${-x:,.2f}")
templates.env.filters["fromjson"] = lambda x: json.loads(x) if x else {}

app = FastAPI(title="Anchorline pilot", docs_url=None, redoc_url=None, openapi_url=None)


class RestoreVercelPath:
    """vercel.json rewrites every URL to /api/index?__p=<original path>. Put the original path back."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            from urllib.parse import parse_qsl, urlencode

            pairs = parse_qsl(scope.get("query_string", b"").decode(), keep_blank_values=True)
            orig = [v for k, v in pairs if k == "__p"]
            if orig:
                path = "/" + orig[0].lstrip("/")
                rest = urlencode([(k, v) for k, v in pairs if k != "__p"])
                scope = dict(scope, path=path, raw_path=path.encode(), query_string=rest.encode())
        await self.inner(scope, receive, send)


app.add_middleware(RestoreVercelPath)


@app.middleware("http")
async def require_database_on_vercel(request: Request, call_next):
    import os

    if os.getenv("VERCEL") and settings().database_url.startswith("sqlite") and request.url.path != "/":
        return JSONResponse(status_code=503, content={
            "detail": "Database not configured: add DATABASE_URL (Neon Postgres) in Vercel environment variables "
                      "and redeploy."})
    return await call_next(request)


@app.exception_handler(404)
async def not_found(request: Request, exc):
    # Show what path reached the app (helps diagnose hosting rewrites); no secrets involved.
    return JSONResponse(status_code=404, content={
        "detail": getattr(exc, "detail", "Not Found"), "path": request.url.path,
        "root_path": request.scope.get("root_path", ""), "pages": ["/", "/karthik", "/karthik/portfolio", "/karthik/desk", "/karthik/intel", "/karthik/risk", "/karthik/committee", "/karthik/performance", "/karthik/audit", "/karthik/system", "/family/07", "/owner", "/health"]})


def families() -> list[dict]:
    return json.loads((BASE / "data" / "families.json").read_text(encoding="utf-8"))


def _guard_view(request: Request) -> None:
    tok = settings().dashboard_token
    if tok and not hmac.compare_digest(request.query_params.get("t", ""), tok):
        raise HTTPException(status_code=403, detail="add ?t=<token> to the link")


def _guard_cron(request: Request) -> None:
    secret = settings().cron_secret
    if not secret:
        raise HTTPException(status_code=503, detail="CRON_SECRET not configured")
    auth = request.headers.get("authorization", "")
    given = auth[7:] if auth.lower().startswith("bearer ") else request.query_params.get("key", "")
    if not hmac.compare_digest(given, secret):
        raise HTTPException(status_code=401, detail="unauthorised")


def _link(path: str, **params) -> str:
    from urllib.parse import urlencode

    s = settings()
    q = {k: v for k, v in params.items() if v not in (None, "")}
    if s.dashboard_token:
        q["t"] = s.dashboard_token
    return path + ("?" + urlencode(q) if q else "")


def _ctx(request: Request, **kw):
    s = settings()
    tok = f"?t={s.dashboard_token}" if s.dashboard_token else ""
    return {"request": request, "tok": tok, "pilot_start": s.pilot_start, "pilot_end": s.pilot_end,
            "now_txt": fmt_both(now_utc()), "usd_inr": s.usd_inr, "link": _link, **kw}


def _data():
    from .report import gather

    return gather(since_hours=24)


FAVICON_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="15" fill="#07110D"/><g fill="none" stroke="#2BD982" stroke-width="4.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="32" cy="15" r="5.2"/><path d="M32 20.2V52M21 31h22M12 40c2.6 8 10 12.5 20 12.5S49.4 48 52 40"/></g></svg>')


@app.get("/favicon.svg", include_in_schema=False)
@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(FAVICON_SVG, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


def _wants_loading_screen(request: Request) -> bool:
    """A browser opening the page gets an instant loading screen, which then fetches the full page (2-3 s of live
    broker and database reads) and swaps it in. Scripts, tests, link previews and the screen's own fetch get the
    full page directly."""
    h = request.headers
    return (h.get("sec-fetch-mode") == "navigate" and h.get("sec-fetch-dest", "document") == "document"
            and not h.get("x-al-full") and "full" not in request.query_params)


NO_STORE = {"Cache-Control": "no-store", "Vary": "Sec-Fetch-Mode, X-Al-Full"}


@app.get("/", response_class=HTMLResponse)
def landing(request: Request):
    if _wants_loading_screen(request):
        return templates.TemplateResponse(request, "_loading.html", {"request": request}, headers=NO_STORE)
    # the front door must always open (a link that does not open scores zero), so live numbers are optional
    try:
        g = _data()
        live = {"g": g, **_story(g)}
    except Exception:
        live = {"g": None, "voyage": None, "clock": {}}
    return templates.TemplateResponse(request, "landing.html", _ctx(request, fams=families(), **live), headers=NO_STORE)


WINDOWS = {"24h": 24, "72h": 72, "7d": 168}


def _since(w: str) -> tuple[str, str]:
    from .timeutil import et_day_start_utc_iso, iso
    from datetime import timedelta

    if w == "pilot":
        return "pilot", et_day_start_utc_iso(settings().pilot_start)
    w = w if w in WINDOWS else "24h"
    return w, iso(now_utc() - timedelta(hours=WINDOWS[w]))


def _term(request: Request, page: str, w: str = "24h", **kw):
    """Shared context for the investment-head terminal pages (read-only)."""
    from . import views, weekly
    from .report import gather

    w, since = _since(w)
    g = gather(since_iso=since)
    beats = views.heartbeats()
    llm = views.llm_stats(since)
    flags = views.account_flags()
    risk = views.risk_view(g, flags)
    ctx = dict(g=g, page=page, w=w, since=since, beats=beats, llm=llm, flags=flags, risk=risk,
               clock=views.market_clock(), services=views.services(g, beats, llm),
               notes=views.notifications(g), countdown=views.countdown(g["cond"]),
               fresh=views.freshness(g, beats), v=views, IST=IST, ET=ET, theme=weekly.current_theme(),
               advocate_rejected=sum(1 for t in g["trades"] if t.get("stage") == "advocate" and (t.get("created_at") or "") >= since),
               advocate_passed=sum(1 for t in g["trades"] if "Verdict: proceed" in (t.get("reason_text") or "") and (t.get("created_at") or "") >= since),
               **kw)
    try:  # display extras: a page must still load if any of these fail
        ctx.update(today=views.today(g), pulse=views.pulse(), next_chk=views.next_check(beats))
    except Exception:
        ctx.update(today=None, pulse=[], next_chk=None)
    return _ctx(request, **ctx)


def _render(request: Request, tpl: str, page: str, w: str = "24h", **kw):
    _guard_view(request)
    return templates.TemplateResponse(request, tpl, _term(request, page, w, **kw))


@app.get("/karthik", response_class=HTMLResponse)
def karthik(request: Request, w: str = "24h"):
    from . import views

    _guard_view(request)
    ctx = _term(request, "command", w)
    ctx["funnel"] = views.funnel(ctx["since"])
    ctx["brief"] = views.briefing(ctx["g"], ctx["funnel"], ctx["clock"], ctx["risk"])
    ctx["days"] = views.pilot_days()
    f = {x["key"]: x["n"] for x in ctx["funnel"]}
    ctx["steps_n"] = [f["collected"], f["relevant"], f["scored"], ctx["advocate_passed"], f["executed"]]
    ctx["ribbon"] = views.ribbon(ctx["steps_n"])
    # every trade, newest first; a missing fill time sorts last instead of breaking the page
    ctx["ledger"] = sorted(ctx["g"]["open"] + ctx["g"]["closed_all"], key=lambda t: t.get("entry_filled_at") or "", reverse=True)
    try:
        tt = views.pick_trail(ctx["g"])
        ctx["trail_t"], ctx["trail"] = (tt, views.trail(tt, ctx["g"]["cond"].min_score, ctx["g"]["cond"])) if tt else (None, [])
    except Exception:
        ctx["trail_t"], ctx["trail"] = None, []
    try:
        ctx["voyage"] = views.voyage(ctx["g"])
    except Exception:  # the chart is optional; the page must still load
        ctx["voyage"] = None
    return templates.TemplateResponse(request, "overview.html", ctx)


@app.get("/karthik/classic", response_class=HTMLResponse)
def karthik_classic(request: Request):
    """The original single-page view, kept for reference."""
    _guard_view(request)
    return templates.TemplateResponse(request, "karthik.html", _ctx(request, g=_data()))


@app.get("/karthik/portfolio", response_class=HTMLResponse)
def k_portfolio(request: Request, w: str = "pilot"):
    from . import views

    _guard_view(request)
    ctx = _term(request, "portfolio", w)
    ctx["an"] = views.analytics(ctx["g"])
    return templates.TemplateResponse(request, "t_portfolio.html", ctx)


@app.get("/karthik/desk", response_class=HTMLResponse)
def k_desk(request: Request, w: str = "24h"):
    from . import views

    _guard_view(request)
    ctx = _term(request, "desk", w)
    ctx["funnel"] = views.funnel(ctx["since"])
    ctx["ideas"] = [t for t in reversed(ctx["g"]["trades"]) if (t.get("created_at") or "") >= ctx["since"]]
    return templates.TemplateResponse(request, "t_desk.html", ctx)


@app.get("/karthik/idea/{tid}", response_class=HTMLResponse)
def k_idea(request: Request, tid: str):
    _guard_view(request)
    ctx = _term(request, "desk", "pilot")
    t = next((x for x in ctx["g"]["trades"] if x["id"] == tid), None)
    if t is None:
        raise HTTPException(status_code=404, detail="unknown idea")
    ctx["t"] = t
    return templates.TemplateResponse(request, "t_idea.html", ctx)


@app.get("/karthik/intel", response_class=HTMLResponse)
def k_intel(request: Request, w: str = "24h"):
    from . import views

    _guard_view(request)
    ctx = _term(request, "intel", w)
    ctx["news"] = views.news(ctx["since"], limit=600)
    return templates.TemplateResponse(request, "t_intel.html", ctx)


@app.get("/karthik/risk", response_class=HTMLResponse)
def k_risk(request: Request):
    return _render(request, "t_risk.html", "risk", "pilot")


@app.get("/karthik/committee", response_class=HTMLResponse)
def k_committee(request: Request):
    from . import views

    _guard_view(request)
    ctx = _term(request, "committee", "pilot")
    ctx["diffs"] = views.condition_diffs(ctx["g"]["conditions_history"])
    return templates.TemplateResponse(request, "t_committee.html", ctx)


@app.get("/karthik/performance", response_class=HTMLResponse)
def k_performance(request: Request):
    from . import views, weekly

    _guard_view(request)
    ctx = _term(request, "performance", "pilot")
    ctx["an"] = views.analytics(ctx["g"])
    ctx["week"] = weekly.week_counts()
    return templates.TemplateResponse(request, "t_performance.html", ctx)


@app.get("/karthik/audit", response_class=HTMLResponse)
def k_audit(request: Request, w: str = "24h"):
    from . import views

    _guard_view(request)
    ctx = _term(request, "audit", w)
    ctx["feed"] = views.activity(ctx["g"], views.news(ctx["since"], limit=300), 600)
    return templates.TemplateResponse(request, "t_audit.html", ctx)


@app.get("/karthik/system", response_class=HTMLResponse)
def k_system(request: Request):
    from . import views

    _guard_view(request)
    ctx = _term(request, "system", "24h")
    ctx["jobs"] = views.job_history(300)
    ctx["jstats"] = views.job_stats(ctx["jobs"])
    ctx["ai_cap"] = settings().daily_llm_budget_usd
    return templates.TemplateResponse(request, "t_system.html", ctx)


@app.get("/karthik/api/curve")
def k_api_curve(request: Request, range: str = "PILOT"):
    from . import views

    _guard_view(request)
    return JSONResponse(json.loads(json.dumps(views.curve(range.upper()), default=str)))


@app.get("/karthik/api/bars/{tid}")
def k_api_bars(request: Request, tid: str):
    from sqlalchemy import select

    from . import db, views

    _guard_view(request)
    t = db.one(select(db.trades).where(db.trades.c.id == tid))
    if not t:
        raise HTTPException(status_code=404, detail="unknown trade")
    return JSONResponse(json.loads(json.dumps(views.bars_for_trade(t), default=str)))


@app.get("/karthik/api/pulse")
def k_api_pulse(request: Request):
    """Small live payload for the header (market clock, heartbeats, equity)."""
    from . import views

    _guard_view(request)
    beats = views.heartbeats()
    clock = views.market_clock()
    return JSONResponse(json.loads(json.dumps({"clock": clock, "beats": beats, "now": now_utc()}, default=str)))


def _story(g: dict) -> dict:
    """What the owner and family pages share with the overview: the journey chart, the days and the risk read-out."""
    from . import views

    try:
        voyage = views.voyage(g)
    except Exception:  # the chart is optional; the page must still load
        voyage = None
    return {"voyage": voyage, "days": views.pilot_days(), "daybars": views.daily_bars(g), "clock": views.market_clock(),
            "risk": views.risk_view(g, views.account_flags())}


@app.get("/owner", response_class=HTMLResponse)
def owner(request: Request):
    from . import views

    _guard_view(request)
    g = _data()
    jobs = views.job_history(300)
    ok = sum(1 for r in jobs if r["ok"])
    beats = views.heartbeats()
    llm = views.llm_stats(g["since"])
    return templates.TemplateResponse(request, "owner.html", _ctx(
        request, g=g, jobs_ok_pct=(ok / len(jobs) * 100) if jobs else None, jobs_n=len(jobs),
        ai_total=sum(c["llm_usd"] for c in g["cost_by_day"]), services=views.services(g, beats, llm),
        countdown=views.countdown(g["cond"]), **_story(g)))


@app.get("/family", response_class=HTMLResponse)
@app.get("/family/{fid}", response_class=HTMLResponse)
def family(request: Request, fid: str = "07"):
    _guard_view(request)
    fam = next((f for f in families() if f["id"] == fid), None)
    if fam is None:
        raise HTTPException(status_code=404, detail="unknown family")
    g = _data()
    return templates.TemplateResponse(request, "family.html", _ctx(request, g=g, fam=fam, **_story(g)))


@app.get("/health")
def health():
    from . import db

    beats = {j: db.kv_get(f"heartbeat:{j}") for j in ("fast", "think", "analyse")}
    ages = {}
    for j, b in beats.items():
        ages[j] = None if not b else round((now_utc() - parse_iso(b)).total_seconds() / 60, 1)
    return JSONResponse({"ok": True, "heartbeat_minutes_ago": ages, "paper_only": True})


@app.api_route("/api/cron/fast", methods=["GET", "POST"])
def cron_fast(request: Request):
    _guard_cron(request)
    from .jobs import fast_tick

    return JSONResponse(json.loads(json.dumps(fast_tick(), default=str)))


@app.post("/api/cron/alert")
async def cron_alert(request: Request):
    """Called by the outside watchdog (GitHub Actions) to email an alert. Secret-protected, rate-limited."""
    _guard_cron(request)
    from . import watchdog

    body = await request.json()
    kind = str(body.get("kind") or "outside")[:40]
    message = str(body.get("message") or "").strip()[:500]
    if not message:
        raise HTTPException(status_code=400, detail="message required")
    return JSONResponse({"sent": watchdog.alert(kind, message)})


@app.get("/api/admin/check")
def admin_check(request: Request, send_test: int = 0):
    """Same checks as scripts/check_setup.py, run with the deployed keys. Secret-protected; returns no secrets."""
    _guard_cron(request)
    from .selfcheck import run_checks

    return JSONResponse(json.loads(json.dumps(run_checks(send_test=bool(send_test)), default=str)))


@app.post("/api/admin/lock-account")
def admin_lock_account(request: Request):
    """Paper account: margin 1x, no shorting (same as scripts/setup_account.py)."""
    _guard_cron(request)
    from .selfcheck import lock_account

    return JSONResponse(json.loads(json.dumps(lock_account(), default=str)))


@app.get("/api/admin/evals")
def admin_evals(request: Request, offset: int = 0, limit: int = 6):
    """Run a slice of the LLM eval cases (keeps each call under the 60 s function limit)."""
    _guard_cron(request)
    import sys

    sys.path.insert(0, str(BASE.parent))
    from evals.run_evals import run_slice

    return JSONResponse(run_slice(offset=offset, limit=min(limit, 8), workers=8))


def dispatch_self(path: str) -> JSONResponse:
    """Start the slow job as its OWN function run and answer at once.

    cron-job.org waits at most 30 s and switches a job off after ~25 "failures"; think/analyse need up to ~55 s.
    So the scheduler's call starts a second request to this same site and returns within a few seconds. The second
    run keeps going to the end even though nobody waits for its answer (Vercel finishes a request whose caller left).
    """
    import httpx

    s = settings()
    if not s.public_url:
        return JSONResponse({"dispatched": False, "error": "PUBLIC_URL is not set"}, status_code=500)
    url = s.public_url.rstrip("/") + path
    try:
        httpx.get(url, headers={"Authorization": f"Bearer {s.cron_secret}"},
                  timeout=httpx.Timeout(connect=5.0, read=3.0, write=5.0, pool=5.0))
    except httpx.ReadTimeout:
        pass  # expected: the job is running and we do not wait for it
    except httpx.HTTPError as e:
        return JSONResponse({"dispatched": False, "error": e.__class__.__name__}, status_code=502)
    return JSONResponse({"dispatched": True, "path": path}, status_code=200)


@app.api_route("/api/cron/analyse", methods=["GET", "POST"])
def cron_analyse(request: Request):
    _guard_cron(request)
    if request.query_params.get("async") == "1":
        return dispatch_self("/api/cron/analyse")
    from .jobs import analyse_tick

    return JSONResponse(json.loads(json.dumps(analyse_tick(), default=str)))


@app.api_route("/api/cron/think", methods=["GET", "POST"])
def cron_think(request: Request):
    _guard_cron(request)
    if request.query_params.get("async") == "1":
        return dispatch_self("/api/cron/think")
    from .jobs import think_tick

    return JSONResponse(json.loads(json.dumps(think_tick(), default=str)))
