"""Permanent billing failures must not consume another task or count as a score."""


def exhausted(message):
    text = message.lower()
    if "http 402" in text and "budget exceeded" in text:
        return True
    return any(
        code in text
        for code in ("credit_balance_exhausted", "no credits remaining", "insufficient_quota")
    )
