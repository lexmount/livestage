"""Permanent billing failures must not consume another task or count as a score."""


def exhausted(message):
    return any(code in message.lower() for code in (
        "credit_balance_exhausted", "no credits remaining", "insufficient_quota",
    ))
