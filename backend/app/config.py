import os
from datetime import timedelta

DATABASE_URL = os.environ.get("DATABASE_URL", "")
VERSION = os.environ.get("RENDER_GIT_COMMIT", "local")[:7]
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get(
    "ALLOWED_ORIGINS", "http://localhost:3000").split(",") if o.strip()]

# Optional. Without a key, every payment is simulated.
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
STRIPE_ORDER_EVERY_SECONDS = 10

# Optional. Without a key, the AI investigator is switched off.
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
AI_MODEL = os.environ.get("AI_MODEL", "openai/gpt-oss-120b")
# Groq's free plan allows 100 requests and 200,000 tokens in any 24 hours. Stay below that.
AI_REQUESTS_PER_DAY = 90
AI_TOKENS_PER_DAY = 180_000
# The most one investigation may need. Most take 2 or 3 requests and about 2,000 tokens.
AI_REQUESTS_PER_CASE = 6
AI_TOKENS_PER_CASE = 10_000
AI_CASES_PER_DAY_PER_VISITOR = 5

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
LATE_PAYOUTS_ARRIVE_WITHIN = timedelta(seconds=8)
# How long money travels between the processor and the bank, with time to spare.
PAYOUT_TRAVELS_FOR = timedelta(seconds=1)
# A payout still missing this long after its window is probably not just late.
SECOND_LOOK_AFTER = timedelta(seconds=10)

# Free database storage is limited, so old demo data is cleared.
MAX_PAYMENTS = int(os.environ.get("MAX_PAYMENTS", 20_000))

FAULTS_PER_MINUTE_PER_VISITOR = 10
FAULTS_PER_MINUTE_TOTAL = 60
DECISIONS_PER_MINUTE_PER_VISITOR = 20
