from django.conf import settings


def run_check(service, key, *, order):
    settings.EXAMPLE_RECEIVER.send(service, key, order=order)


def verify_check(service, key, *, order):
    settings.EXAMPLE_RECEIVER.verify(service, key, order=order)
