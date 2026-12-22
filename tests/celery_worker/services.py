from django.conf import settings


def charge_card(key, *, order):
    return settings.EXAMPLE_RECEIVER.send("charge", key, order=order)


def ship_order(key, *, order, receipt):
    return settings.EXAMPLE_RECEIVER.send("ship", key, order=order, receipt=receipt)
