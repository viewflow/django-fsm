from django.conf import settings


def debit_account(key: str, *, amount: int) -> str:
    return settings.EXAMPLE_RECEIVER.send("debit", key, amount=amount)


def credit_account(key: str, *, amount: int, debit: str) -> None:
    settings.EXAMPLE_RECEIVER.send("credit", key, amount=amount, debit=debit)


def verify_credit(key: str, *, amount: int, debit: str) -> None:
    settings.EXAMPLE_RECEIVER.verify("credit", key, amount=amount, debit=debit)


def refund_debit(key: str, *, debit: str) -> None:
    settings.EXAMPLE_RECEIVER.send("refund", key, debit=debit)
