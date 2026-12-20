from django.conf import settings


def debit_account(key, *, amount):
    return settings.EXAMPLE_RECEIVER.send("debit", key, amount=amount)


def credit_account(key, *, amount, debit):
    settings.EXAMPLE_RECEIVER.send("credit", key, amount=amount, debit=debit)


def verify_credit(key, *, amount, debit):
    settings.EXAMPLE_RECEIVER.verify("credit", key, amount=amount, debit=debit)


def refund_debit(key, *, debit):
    settings.EXAMPLE_RECEIVER.send("refund", key, debit=debit)
