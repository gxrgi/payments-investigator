"""The kinds of event each party can report."""
ORDER_PLACED = "shop.order_placed"
CAPTURED = "processor.captured"
SETTLED = "bank.settled"

# Each party's other records. The matching engine ignores them; they are what an
# investigation looks through.
REFUNDED = "processor.refunded"
PAYOUT_SENT = "processor.payout_sent"
PAYOUT_HELD = "processor.payout_held"
UNMATCHED_CREDIT = "bank.unmatched_credit"
RECORDS = (REFUNDED, PAYOUT_SENT, PAYOUT_HELD, UNMATCHED_CREDIT)

# A person approved a fix.
FIX_APPROVED = "review.fix_approved"
