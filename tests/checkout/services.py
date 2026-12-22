from django.conf import settings


def reserve_stock(key: str, *, order: int) -> str:
    return settings.EXAMPLE_RECEIVER.send("reserve", key, order=order)


def charge_card(key: str, *, order: int) -> str:
    return settings.EXAMPLE_RECEIVER.send("pay", key, order=order)


def ship_order(key: str, *, reservation: str, receipt: str) -> None:
    settings.EXAMPLE_RECEIVER.send(
        "dispatch", key, reservation=reservation, receipt=receipt
    )


def release_stock(key: str, *, reservation: str) -> None:
    settings.EXAMPLE_RECEIVER.send("release", key, reservation=reservation)
