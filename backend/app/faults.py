"""What can go wrong, and which mismatch each cause shows up as.

The matching engine can only see the symptom. Several causes share one, so telling
them apart means looking at the other records each party keeps.
"""
from .matching import DUPLICATE_CHARGE, MISSING_SETTLEMENT, SETTLEMENT_MISMATCH, WRONG_FEE

CHARGE_RETRIED = "charge_retried"          # one checkout, charged again by mistake
SECOND_PURCHASE = "second_purchase"        # two real checkouts, the shop lost an order
FEE_OVERCHARGED = "fee_overcharged"
FOREIGN_CARD = "foreign_card"              # the contract allows a higher fee here
PAYOUT_LOST = "payout_lost"                # sent, never arrived
PAYOUT_MISDIRECTED = "payout_misdirected"  # arrived under a mistyped reference
PAYOUT_HELD = "payout_held"                # never sent, stopped for review
UNREPORTED_REFUND = "unreported_refund"    # the processor never told the shop
BANK_FEE = "bank_fee"                      # the bank kept part of the payout

SYMPTOM_OF = {
    CHARGE_RETRIED: DUPLICATE_CHARGE,
    SECOND_PURCHASE: DUPLICATE_CHARGE,
    FEE_OVERCHARGED: WRONG_FEE,
    FOREIGN_CARD: WRONG_FEE,
    PAYOUT_LOST: MISSING_SETTLEMENT,
    PAYOUT_MISDIRECTED: MISSING_SETTLEMENT,
    PAYOUT_HELD: MISSING_SETTLEMENT,
    UNREPORTED_REFUND: SETTLEMENT_MISMATCH,
    BANK_FEE: SETTLEMENT_MISMATCH,
}
CAUSES = tuple(SYMPTOM_OF)

# Not a fault: the payout is slow and will arrive. It looks just like a missing one at first.
PAYOUT_LATE = "payout_late"

# What each dashboard button does. "surprise" picks any cause.
BUTTONS = {
    DUPLICATE_CHARGE: CHARGE_RETRIED,
    WRONG_FEE: FEE_OVERCHARGED,
    MISSING_SETTLEMENT: PAYOUT_LOST,
}
