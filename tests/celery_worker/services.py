from django.conf import settings


def charge_card(key: str, *, order: int) -> str:
    return settings.EXAMPLE_RECEIVER.send("charge", key, order=order)


def ship_order(key: str, *, order: int, receipt: str) -> str:
    return settings.EXAMPLE_RECEIVER.send("ship", key, order=order, receipt=receipt)
