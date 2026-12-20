"""python -m tests.checkout.demo"""

import os

from tests.example_support import crash_worker, run


def worker(_remote):
    from .models import Checkout

    order = Checkout.objects.get()
    order.reserve()
    order.pay()
    os._exit(17)  # Payment committed, but the dispatch job never reached the queue.


def dispatch_paid():
    from .models import Checkout

    for order in Checkout.objects.filter(Checkout.state.ready("paid")):
        order.dispatch()


def demo(remote):
    from .models import Checkout

    order = Checkout.objects.create()
    crash_worker(__package__, remote)
    order.refresh_from_db()
    print("Worker stopped after payment:", order.state)
    dispatch_paid()
    dispatch_paid()
    order.refresh_from_db()
    print(
        "After two scans:",
        order.state,
        "payments:",
        len(remote.calls("pay")),
        "shipments:",
        len(remote.calls("dispatch")),
    )


if __name__ == "__main__":
    run(__package__, demo, worker)
