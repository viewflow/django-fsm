"""python -m tests.webhooks.demo"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import transaction
from django_fsm import RecoveryConflict
from tests.example_support import Receiver, crash_worker, run

from .services import verify_delivery

if TYPE_CHECKING:
    from .models import OrderPaid


@transaction.atomic
def enqueue(event: str) -> None:
    from .models import OrderPaid

    for name in ("warehouse", "billing", "crm"):
        OrderPaid.objects.get_or_create(event=event, destination=name)


def deliver() -> None:
    from .models import OrderPaid

    for row in OrderPaid.objects.filter(OrderPaid.state.ready("pending")).order_by(
        "pk"
    ):
        row.send()


def worker(remote: Receiver) -> None:
    remote.crash = "billing"  # Stop after billing accepts the event.
    deliver()


def confirm(row: OrderPaid) -> None:
    if row.state_key is None:
        raise RecoveryConflict("No interrupted delivery to confirm")
    verify_delivery(row.destination, row.state_key, event=row.event)
    row.send.reconcile(row.state_key)


def demo(remote: Receiver) -> None:
    from .models import OrderPaid

    enqueue("order-42-paid")
    crash_worker(__package__, remote)
    deliver()
    print(
        "After restart:",
        list(OrderPaid.objects.order_by("pk").values_list("destination", "state")),
    )
    billing = OrderPaid.objects.get(destination="billing")
    confirm(billing)
    print("Verified billing:", billing.state, "total deliveries:", remote.effects())


if __name__ == "__main__":
    run(__package__, demo, worker)
