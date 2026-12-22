"""python -m tests.webhooks.demo"""

from django.db import transaction
from tests.example_support import crash_worker, run

from .services import verify_delivery


@transaction.atomic
def enqueue(event):
    from .models import OrderPaid

    for name in ("warehouse", "billing", "crm"):
        OrderPaid.objects.get_or_create(event=event, destination=name)


def deliver():
    from .models import OrderPaid

    for row in OrderPaid.objects.filter(OrderPaid.state.ready("pending")).order_by(
        "pk"
    ):
        row.send()


def worker(remote):
    remote.crash = "billing"  # Stop after billing accepts the event.
    deliver()


def confirm(row):
    verify_delivery(row.destination, row.state_key, event=row.event)
    row.send.reconcile(row.state_key)


def demo(remote):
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
