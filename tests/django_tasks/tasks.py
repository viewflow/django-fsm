from django.tasks import task

from django_fsm import ConcurrentTransition

from .models import Payment


@task
def charge_payment(pk: int) -> None:
    payment = Payment.objects.filter(Payment.state.ready("pending"), pk=pk).first()
    if payment:
        try:
            payment.charge()
        except ConcurrentTransition:
            return  # Another worker changed this row.


def scan_pending() -> None:
    ready = Payment.objects.filter(Payment.state.ready("pending"))
    for pk in ready.values_list("pk", flat=True):
        charge_payment.enqueue(pk)
