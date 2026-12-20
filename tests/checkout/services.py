from django.conf import settings


def reserve_stock(key, *, order):
    return settings.EXAMPLE_RECEIVER.send("reserve", key, order=order)


def charge_card(key, *, order):
    return settings.EXAMPLE_RECEIVER.send("pay", key, order=order)


def ship_order(key, *, reservation, receipt):
    settings.EXAMPLE_RECEIVER.send(
        "dispatch", key, reservation=reservation, receipt=receipt
    )


def release_stock(key, *, reservation):
    settings.EXAMPLE_RECEIVER.send("release", key, reservation=reservation)
