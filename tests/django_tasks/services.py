from django.conf import settings


def charge_card(key, *, amount):
    return settings.EXAMPLE_RECEIVER.send("charge", key, amount=amount)


def lookup_charge(key, *, amount):
    return settings.EXAMPLE_RECEIVER.verify("charge", key, amount=amount)
