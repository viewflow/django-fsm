from django_fsm import ConcurrentTransition

from .app import app
from .models import Order


@app.task
def charge(pk: int) -> None:
    order = Order.objects.filter(Order.state.ready("confirmed"), pk=pk).first()
    if order:
        try:
            order.charge()
        except ConcurrentTransition:
            return
        ship.delay(pk)


@app.task
def ship(pk: int) -> None:
    order = Order.objects.filter(Order.state.ready("paid"), pk=pk).first()
    if order:
        try:
            order.ship()
        except ConcurrentTransition:
            return


def rescan() -> None:
    for state, task in (("confirmed", charge), ("paid", ship)):
        ready = Order.objects.filter(Order.state.ready(state))
        for pk in ready.values_list("pk", flat=True):
            task.delay(pk)
