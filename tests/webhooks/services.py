from django.conf import settings


def post_webhook(destination: str, key: str, *, event: str) -> None:
    settings.EXAMPLE_RECEIVER.send(destination, key, event=event)


def verify_delivery(destination: str, key: str, *, event: str) -> None:
    settings.EXAMPLE_RECEIVER.verify(destination, key, event=event)
