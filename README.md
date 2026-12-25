# Payments investigator

A live payments system you can break. The shop, the processor and the bank each report what
happened to a payment; this system checks that the three agree and shows its evidence when they don't.
Most payments are simulated. With a Stripe test key, some are charged through Stripe's test mode;
no real money ever moves.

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

## Test it

    cd backend && .venv/bin/python -m pytest

## Retrain the cause ranker

Needed only when the simulator's faults or rates change; a test fails if the model is out of date.

    cd backend && .venv/bin/pip install -r requirements-train.txt
    .venv/bin/python -m training.train_ranker

## Where things are

| Path | What it does |
| --- | --- |
| `backend/app/matching.py` | Decides whether the three records agree |
| `backend/app/stream.py` | Ordered event stream, exactly-once effects, ledger postings |
| `backend/app/faults.py` | The nine causes, and the mismatch each one shows up as |
| `backend/app/ranker.py` | Ranks the possible causes, or says it is unsure |
| `backend/training/` | Trains that model and measures it on unseen cases |
| `backend/app/simulator.py` | Plays the shop, processor and bank, faults included |
| `backend/app/stripe_processor.py` | Charges some orders through Stripe's test mode |
| `backend/app/schema.sql` | Tables, plus the database rules that protect the ledger |
| `frontend/components/dashboard.tsx` | The live dashboard |
