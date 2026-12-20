"""python -m tests.webhooks.demo"""

from django.db import transaction
from tests.example_support import crash_worker, run


@transaction.atomic
def enqueue(event):
    from .models import OrderPaid

    for name in ("warehouse", "billing", "crm"):
        OrderPaid.objects.get_or_create(event=event, destination=name)


def deliver(remote):
    from .models import OrderPaid

    for row in OrderPaid.objects.filter(OrderPaid.state.ready("pending")).order_by(
        "pk"
    ):
        row.send(remote.endpoint(row.destination))


def worker(remote):
    remote.crash = "billing"  # Stop after billing accepts the event.
    deliver(remote)


def confirm(row, remote):
    remote.verify(row.destination, row.state_key, event=row.event)
    row.send.reconcile(row.state_key)


def demo(remote):
    from .models import OrderPaid

    enqueue("order-42-paid")
    crash_worker(__package__, remote)
    deliver(remote)
    print(
        "After restart:",
        list(OrderPaid.objects.order_by("pk").values_list("destination", "state")),
    )
    billing = OrderPaid.objects.get(destination="billing")
    confirm(billing, remote)
    print("Verified billing:", billing.state, "total deliveries:", remote.effects())


if __name__ == "__main__":
    run(__package__, demo, worker)
