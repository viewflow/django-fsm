"""python -m tests.celery_worker.demo"""

from tests.example_support import Receiver
from tests.worker_support import run, run_worker


def worker(count: int, *, crash_before: str = "", crash_after: str = "") -> None:
    assert __package__
    run_worker(
        __package__ + ".worker",
        str(count),
        crash_before=crash_before,
        crash_after=crash_after,
    )


def demo(remote: Receiver) -> None:
    from .models import Order
    from .tasks import charge, rescan, ship

    order = Order.objects.create()
    charge.delay(order.pk)
    worker(2, crash_before=ship.name)
    order.refresh_from_db()
    print("Shipping task lost:", order.state, order.receipt)

    rescan()
    rescan()  # Two schedulers queued the same shipment.
    worker(2)
    order.refresh_from_db()
    print(
        "After restart:",
        order.state,
        "charges:",
        len(remote.calls("charge")),
        "shipments:",
        len(remote.calls("ship")),
    )


if __name__ == "__main__":
    run(__package__, demo)
