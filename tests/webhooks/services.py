from django.conf import settings


def post_webhook(destination, key, *, event):
    settings.EXAMPLE_RECEIVER.send(destination, key, event=event)


def verify_delivery(destination, key, *, event):
    settings.EXAMPLE_RECEIVER.verify(destination, key, event=event)
