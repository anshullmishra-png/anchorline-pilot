# Anchorline Capital: News-Driven Paper-Trading Pilot

An autonomous system that reads public company news and SEC filings, buys US stocks on specific positive events, and sells each one within three trading days. It runs 17–24 Dec 2026 (six US trading days; 24 Dec closes early at 13:00 ET, 25 Dec is a holiday) on an **Alpaca paper account** with pretend money and real prices. It emails a report every evening, follows condition changes sent by email, and serves a dashboard with three views.

> Learning exercise. Paper account only. Nothing here is investment advice.

## How it decides (in one picture)

```
SEC 8-K filings ─┐
Alpaca/Benzinga ─┼─► dedupe + freshness + noise filter (code) ─► triage (cheap Gemini, batched)
news             ┘                                                     │
                                                                       ▼
   market pre-checks (code: tradable, liquid, not already up >12%) ─► thesis (strong Gemini, 100-pt rubric)
                                                                       │
   verification (code: ticker in source metadata, quote found VERBATIM in source, link alive)
                                                                       │
   RISK ENGINE (pure code) ─► bracket order (stop −5%, target +8%) ─► reconcile ─► exit by 3rd session
                                                                       │
                                         closed trade ─► P&L vs SPY ─► source-trust update
```

**The AI proposes. Code decides.** The model has no tools that change anything. Its only output is schema-checked JSON. Every limit lives in [`anchorline/risk.py`](anchorline/risk.py) and [`anchorline/conditions.py`](anchorline/conditions.py), and the tests cover them.

| Committee rule | Where it is enforced |
|---|---|
| Every position comes from a specific news event | `judge.py`: the ticker must appear in the article's metadata, a verbatim quote must be found in the source, and the link must be alive |
| No stock above 10% of the portfolio | `risk.check_entry` sizes new positions at 8% or less. `exit_actions` sells any position that reaches 9.8%. Email can't raise the cap. |
| Sold within 3 trading days | Deadline = 3rd session counting the entry day. The exit sweep runs at 15:30 ET and retries until done. The broker-side stop and target are a backstop. |
| Never run out of cash | 10% cash floor, pending orders counted, the account set to 1× margin with shorting off (`scripts/setup_account.py`) |
| Written, checkable reason | `trades.reason_text`: event, source, time, verbatim quote, link, rubric scores, trust |
| Follow condition changes by email | `inbox.py`: sender authentication, model maps the email to a settings change, code validates it against the hard limits, saves a new version and sends a confirmation reply |
| Learn which sources mislead | `learning.py`: bounded Beta trust per source, updated from return against SPY, which scales position size |
| One theme and watchlist per week | `weekly.py`: the model picks one theme and up to 10 tickers once per ISO week. `judge.py` asks a higher score (+10) of any ticker off the list, or of every ticker before a theme exists. |
| Every trade survives a second check | `judge.py` + `llm.call_json_second_opinion`: a model from a different family (Mistral, then OpenAI) argues against the trade; Gemini only as a labelled last resort. It proceeds only on a clear `proceed` verdict, and both cases are stored in the reason. |
| Sector, company size, funds, sources | `companyinfo.py` + `judge.company_checks`: code checks the official SEC industry code, SEC shares outstanding x live price, SEC fund status and the allowed source list. Free-text rules from email are AI judgement only, and the confirmation reply says so. |
| Weekly source scorecard | `weekly.scorecard_lines()`: source trust and this week's wins and losses, in the Friday and final reports |

## Layout

```
api/index.py            Vercel entry (FastAPI)
anchorline/
  web.py                dashboard routes + /api/cron/fast + /api/cron/think + /health
  jobs.py               the two scheduled ticks
  news.py  judge.py     ingestion, triage, thesis, verification
  risk.py               pure risk engine (entries, sizing, exits, breaches)
  execution.py          orders, reconciliation, exits, guards, snapshots
  inbox.py  mailer.py   email in/out, sender authentication, condition changes
  conditions.py         versioned conditions + hard limits
  learning.py           source trust
  weekly.py             weekly theme, watchlist, source scorecard
  report.py             daily email + all dashboard numbers
  llm.py  prompts.py    Gemini wrapper (cost log, budget cap) + versioned prompts
tests/                  unit and integration tests (pytest; run in CI on every push)
tests/golden/           golden scenarios + market simulator (scripted broker, AI and clock; no network)
evals/                  model evals: email parsing, triage, prompt injection, end-to-end email flows
scripts/                check_setup, setup_account, run_local, reset_db
docs/build_plan.md      decision analysis, rubric and plan
```

## Setup (about 45 minutes)

1. **Alpaca:** at alpaca.markets, open **two paper accounts**, one for the shakedown and one for the pilot (or reset one before the 14th). Copy each account's API key ID and secret. Never use a live account.
2. **Gemini:** create a key at aistudio.google.com. **Second-check AI (recommended):** a free Mistral key (console.mistral.ai, Experiment plan) and an OpenAI key (platform.openai.com, paid and costed against the daily AI budget) as backup, so the AI that argues against each trade is not the one that proposed it. Without them Gemini does the second check and every reason says so.
3. **Gmail:** either (a) a new account with 2-Step Verification and an app password from myaccount.google.com/apppasswords (`MAIL_APP_PASSWORD`), or (b) any Gmail, including a personal one, with OAuth: follow the steps at the top of `scripts/gmail_oauth.py` and set the three `GMAIL_OAUTH_*` variables. In Testing mode Google expires the OAuth token after 7 days, so create it on or after 12 Dec. Either way the system only ever reads mail **from the addresses in `AUTHORIZED_SENDERS`**: nothing else in the mailbox is fetched, stored, shown on the dashboard or replied to.
4. **Database:** in Vercel, go to Storage, then Marketplace, then **Neon Postgres** (free) and copy the `DATABASE_URL`.
5. **Local check:** copy `.env.example` to `.env` and fill it in, then run:
   ```
   pip install -r requirements.txt
   python scripts/check_setup.py --send-test
   python scripts/setup_account.py           # 1x margin, no shorting
   python -m pytest -q
   python evals/run_evals.py                 # every Critical case must pass
   python scripts/simulate.py                # golden scenarios: a scripted week through the real jobs
   ```
6. **Vercel:** use Add New Project and import this GitHub repo (framework: Other). Add every `.env` variable under Settings, then Environment Variables. Deploy, then set `PUBLIC_URL` to the deployment URL and redeploy.
7. **Scheduler (primary): cron-job.org**, three jobs, each with header `Authorization: Bearer <CRON_SECRET>`:
   - `GET {PUBLIC_URL}/api/cron/fast` every **2 minutes** (about 5 s, answers directly)
   - `GET {PUBLIC_URL}/api/cron/think?async=1` every **3 minutes**
   - `GET {PUBLIC_URL}/api/cron/analyse?async=1` every **2 minutes**

   cron-job.org waits at most 30 s and switches off jobs that keep failing, while think and analyse need up to
   about 55 s. With `?async=1` the call starts the job as its own Vercel run and answers within a few seconds.
8. **Watchdog and backup scheduler (GitHub Actions):** in GitHub, open Settings, then Secrets and variables, then Actions. Add a **variable** `APP_URL` (your deployment URL, no trailing slash) and a **secret** `CRON_SECRET`, or with gh: `gh variable set APP_URL --body https://<your-app>.vercel.app` and `gh secret set CRON_SECRET`. Every 10 minutes `watchdog.yml` checks `/health`; only if a job has not checked in for 15 minutes does it start the backup loop (`cron.yml`) and email the investment head, so the two schedulers never run side by side while cron-job.org is healthy. Do not also copy `docs/cron-backup.workflow.yml`.

## Golden scenarios (simulated weeks)

`tests/golden/scenarios.json` holds about 70 scripted situations: simple wins and losses, stops and gaps, news the
filters must drop, AI answers the code must overrule, broker errors, every risk limit, holidays, early closes and the
pilot's last day. `scripts/simulate.py` replays each one through the real `think`, `analyse` and `fast` jobs with a
simulated clock, broker and AI (no network, keys, real database or email), checks the outcome and writes
`evals/results/golden_report.md`. A scenario marked `known_gap` describes correct behaviour the build does not have
yet; CI expects it to fail until the gap is fixed. Add a scenario by copying a similar one and changing the story,
prices or scripted AI answers; times are written as `D2 10:00` (10:00 US Eastern on the second day of the week).

## Shakedown (Wed 16 Dec, from 20:00 IST)

Use the **shakedown** paper keys and set `PILOT_START=2026-12-16`, `PILOT_END=2026-12-16`, `MAIL_SINCE=2026-12-15`, `REPORT_TO=<your email>`, `AUTHORIZED_SENDERS=<a second email of yours>,squad_1@pg27.mesaschool.co` (the system ignores mail sent from its own address, so test from a different one). Then check the following:
- Entries appear after 09:45 ET (20:15 IST). Open a trade on the dashboard: does the link open, and does the quote appear in the article?
- Send yourself a condition change ("keep 30% cash"). A confirmation reply should arrive within about 5 minutes, and the dashboard should show conditions v2.
- Send one from an unlisted address. It should show as ignored, with no reply.
- The 3-session exit and the Friday flatten.
- The `/health` heartbeat stays under 5 minutes during market hours.

## Go-live (submit by Wed 16 Dec, midnight IST)

1. Switch the keys to the **pilot** paper account and run `python scripts/setup_account.py` against it.
2. Set `PILOT_START=2026-12-16`, `PILOT_END=2026-12-31`, `REPORT_TO=squad_1@pg27.mesaschool.co`, `AUTHORIZED_SENDERS=squad_1@pg27.mesaschool.co`, `MAIL_SINCE=2026-12-16`. The window lives in one place: `settings.py` defaults to the same two dates, and every page, email and report reads them from there. If the graders' window turns out different, change only these three dates; set the end later rather than earlier.
3. `python scripts/reset_db.py --yes-delete-everything` (with the production `DATABASE_URL`) so graders see only pilot data.
4. Redeploy, then open `/`, `/karthik`, `/family/07` and `/owner` on a phone over mobile data.
5. Submit the dashboard URL, this repo, the **pilot** paper key pair (through the form) and the system's email address.

## Operating it (for someone who is not the builder)

- **Who may do what:** only the investment head (Karthik) can change the pilot. **An unsigned instruction from the authorised address is treated as the investment head's** (changes come from this address, and only mail that passes the sender checks gets this far): it is applied within the hard limits, and the reply says so and offers "undo the last change". A **forwarded** instruction is held: the safer parts apply at once, the rest waits for "Yes, apply it - Karthik". Mr Anand and the family contacts get answers (a family sees only its own share) but nothing they ask is applied; their requests appear under "Requests for you" in the next daily report. An email that claims to be from the authorised address but fails the mail server's sender check (DKIM/SPF/DMARC) is blocked, never answered, and Karthik gets a separate alert at once (at most 3 a day) with its subject and first lines.
- **Pause new trades:** email "Stop opening new positions. — Karthik". To resume, email "You can start trading again. — Karthik". Exits always keep running.
- **Sell everything:** email "Close all open positions now. — Karthik". This also pauses buying until you send the resume email.
- **Logs:** the dashboard's System health section, the `events` and `job_runs` tables, and Vercel's function logs.
- **AI cost:** the `llm_calls` table records every call's model, tokens, cost and prompt version. `DAILY_LLM_BUDGET_USD` caps spend. Once it's reached, analysis stops for the day while exits and reports continue.
- **Run without Vercel:** `python scripts/run_local.py` runs the same loop on any machine.

## Default assumptions (the case doesn't specify these)

A completed trade is a full buy-and-sell round trip. "Within three trading days" counts the entry day as day 1. The 10% cap holds at all times. Trading is long-only with no margin. All positions are flat before the close on the last pilot day (by 12:30 ET on Thu 24 Dec, an early-close day). Family shares are illustrative and add up to 100%. Stocks only, no ETFs. Gemini prices in `settings.py` need checking against Google's price list.
