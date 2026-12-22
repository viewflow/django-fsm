from django.conf import settings


def charge_card(key: str, *, amount: int) -> str:
    return settings.EXAMPLE_RECEIVER.send("charge", key, amount=amount)


def lookup_charge(key: str, *, amount: int) -> str:
    return settings.EXAMPLE_RECEIVER.verify("charge", key, amount=amount)
