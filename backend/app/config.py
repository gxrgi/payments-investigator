import os
from datetime import timedelta

DATABASE_URL = os.environ.get("DATABASE_URL", "")
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get(
    "ALLOWED_ORIGINS", "http://localhost:3000").split(",") if o.strip()]

# Optional. Without a key, every payment is simulated.
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
STRIPE_ORDER_EVERY_SECONDS = 10

TICK_SECONDS = 0.5
PAYMENTS_PER_SECOND = 1.2
BACKGROUND_FAULT_RATE = 0.03
LATE_SETTLEMENT_RATE = 0.02
RELEASED_HOLD_RATE = 0.03
UNRELATED_CREDITS_PER_SECOND = 0.02
# How often the record that would settle a fault's cause is missing. Then the honest
# answer is "unsure".
HIDDEN_CLUE_RATE = 0.2

# Real payouts take days. The demo squeezes that into seconds.
SETTLEMENT_WINDOW = timedelta(seconds=8)
# A payout still missing this long after its window is probably not just late.
SECOND_LOOK_AFTER = timedelta(seconds=10)

# Free database storage is limited, so old demo data is cleared.
MAX_PAYMENTS = 20_000

FAULTS_PER_MINUTE_PER_VISITOR = 10
FAULTS_PER_MINUTE_TOTAL = 60
