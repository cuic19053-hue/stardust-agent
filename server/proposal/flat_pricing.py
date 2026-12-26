"""Server-side prices for a user-facing chat turn, in ledger micro-units."""
import secrets

# One point equals 100,000 ledger micro-units. Charge 0.80–1.20 points
# inclusive in 0.01-point steps; persist the selected amount with the turn.
CHAT_MIN_MICRO = 80_000
CHAT_STEP_MICRO = 1_000
CHAT_STEPS = 41


def choose_chat_price_micro() -> int:
    return CHAT_MIN_MICRO + CHAT_STEP_MICRO * secrets.randbelow(CHAT_STEPS)
