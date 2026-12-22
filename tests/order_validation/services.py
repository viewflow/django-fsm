from django.conf import settings


def run_check(service: str, key: str, *, order: int) -> None:
    settings.EXAMPLE_RECEIVER.send(service, key, order=order)


def verify_check(service: str, key: str, *, order: int) -> None:
    settings.EXAMPLE_RECEIVER.verify(service, key, order=order)
