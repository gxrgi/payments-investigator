# Payments investigator

[![Tests](https://github.com/gxrgi/payments-investigator/actions/workflows/ci.yml/badge.svg)](https://github.com/gxrgi/payments-investigator/actions/workflows/ci.yml)
[![Daily check of the live site](https://github.com/gxrgi/payments-investigator/actions/workflows/live.yml/badge.svg)](https://github.com/gxrgi/payments-investigator/actions/workflows/live.yml)

A live payments system you can break. The shop, the processor and the bank each report what
happened to a payment; this system checks that the three agree and shows its evidence when they don't.
An AI can then investigate why, citing the records that prove it. A person approves every fix.
Most payments are simulated. With a Stripe test key, some are charged through Stripe's test mode;
no real money ever moves.

[Live demo](https://payments-investigator.vercel.app) ·
[Scorecard](https://payments-investigator.vercel.app/scorecard): how often it is right, and how much it can take

[![An AI names the cause of a double charge and shows its proof](frontend/public/demo.jpg)](https://payments-investigator.vercel.app/demo.mp4)

▶ [Watch the demo](https://payments-investigator.vercel.app/demo.mp4) (55 seconds)

## Run it locally

Needs Python 3.11 and Node 22 or newer. No database to install.

    cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
    .venv/bin/python run_local.py            # API on :8000

    cd frontend && npm install && npm run dev  # dashboard on :3000

## Connect Stripe (optional)

Copy `backend/.env.example` to `backend/.env` and paste in a Stripe **test** key, then restart the API.
Live keys are refused. Locally that is enough: the app looks up any charge it hasn't heard about.
When deployed, also add a webhook to `/api/stripe/webhook` for `charge.succeeded` and
`charge.updated`, and set `STRIPE_WEBHOOK_SECRET`.

## Connect the AI investigator (optional)

Paste a [Groq](https://console.groq.com/keys) API key into `backend/.env` as `GROQ_API_KEY` and restart
the API. The free plan is enough: the app counts every request in the database and stops below the
plan's daily limit. Without a key, everything else still works.

## Test it

    cd backend && .venv/bin/python -m pytest

## Measure it

Each of these saves its result for the scorecard page. The first two need nothing but the code.

    cd backend
    .venv/bin/python -m loadtest speed --save speed        # payments a second, until it falls behind
    .venv/bin/python -m loadtest crashes --save crashes    # kill it 20 times: is anything lost?
    .venv/bin/python -m loadtest viewers --save viewers    # dashboards open at once
    .venv/bin/python -m evals --cases 18                   # the real AI, on cases with known answers

To compare with another version, check it out in a second folder and add `--code that/folder/backend`.

## Watch it (optional)

Set `OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_EXPORTER_OTLP_HEADERS` to any OpenTelemetry address, such
as Grafana Cloud's free plan. The server then sends its numbers every minute, a trace of every AI
investigation and one in 50 updates. Without them, nothing is sent.

## Updates and the daily check

Every push to `main` runs the tests. If they pass, GitHub tells Render to update the server, waits
for the new version, and uses the live site like a visitor would: it breaks a payment, waits for it
to be caught and asks the AI why. The same check runs every morning. This needs one secret on
GitHub, `RENDER_DEPLOY_HOOK`, from the service's Settings page on Render.

## Retrain the cause ranker

Needed only when the simulator's faults or rates change; a test fails if the model is out of date.

    cd backend && .venv/bin/pip install -r requirements-train.txt
    .venv/bin/python -m training.train_ranker

## Where things are

| Path | What it does |
| --- | --- |
| `backend/app/matching.py` | Decides whether the three records agree |
| `backend/app/stream.py` | Ordered event stream, exactly-once effects, ledger postings |
| `backend/app/feed.py` | The live feed: compressed once, shared by everyone watching |
| `backend/app/faults.py` | The nine causes, and the mismatch each one shows up as |
| `backend/app/ranker.py` | Ranks the possible causes, or says it is unsure |
| `backend/app/investigator.py` | The AI: which records it can look up, and how its answer is checked |
| `backend/app/ai.py` | Calls the AI model and enforces the daily limit |
| `backend/app/fixes.py` | The proof each cause needs, and the fix it leads to |
| `backend/app/review.py` | Asking for an investigation, and approving or rejecting its fix |
| `backend/app/telemetry.py` | Numbers and traces for monitoring |
| `backend/app/simulator.py` | Plays the shop, processor and bank, faults included |
| `backend/app/stripe_processor.py` | Charges some orders through Stripe's test mode |
| `backend/app/schema.sql` | Tables, plus the database rules that protect the ledger |
| `backend/training/` | Trains the cause ranker and measures it on unseen cases |
| `backend/evals/` | Tests the real AI on cases whose cause we know |
| `backend/loadtest/` | Finds the limits: speed, viewers, and crashes |
| `backend/live_check.py` | The daily check of the live site |
| `frontend/components/dashboard.tsx` | The live dashboard |
| `frontend/components/investigations.tsx` | The AI's findings and the approve and reject buttons |
| `frontend/app/scorecard/page.tsx` | The scorecard, built from the results in `frontend/data/` |
