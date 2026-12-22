"""python -m tests.django_tasks.demo"""

from tests.example_support import Receiver
from tests.worker_support import run, run_worker


def worker(crash_after: str = "") -> None:
    run_worker(
        "django", "db_worker", "--batch", "--no-startup-delay", crash_after=crash_after
    )


def demo(remote: Receiver) -> None:
    from .models import Payment
    from .tasks import charge_payment, scan_pending

    payment = Payment.objects.create(amount=100)
    charge_payment.enqueue(payment.pk)
    worker(crash_after="charge")
    payment.refresh_from_db()
    print("Worker died before recording the receipt:", payment.state, payment.state_key)

    scan_pending()
    charge_payment.enqueue(payment.pk)  # Even a duplicate cannot start a new charge.
    worker()
    payment.refresh_from_db()
    payment.confirm_charge()
    print(
        "Verified with the bank:",
        payment.state,
        "charges:",
        len(remote.calls("charge")),
    )


if __name__ == "__main__":
    run(__package__, demo)
