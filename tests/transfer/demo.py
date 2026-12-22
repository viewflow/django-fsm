"""python -m tests.transfer.demo"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django_fsm import RecoveryConflict
from tests.example_support import Declined, Receiver, run

from .services import verify_credit

if TYPE_CHECKING:
    from .models import Transfer


def send(amount: int) -> Transfer:
    from .models import Transfer

    transfer = Transfer.objects.create(amount=amount)
    transfer.debit()
    try:
        transfer.credit()
    except TimeoutError:
        return transfer  # The destination may already have credited the account.
    except Declined as refusal:
        transfer.credit.reconcile(refusal.key, via=transfer.reject)
        transfer.refund()
    return transfer


def confirm_credit(transfer: Transfer) -> None:
    key = transfer.state_key
    if key is None:
        raise RecoveryConflict("No interrupted credit to confirm")
    verify_credit(key, amount=transfer.amount, debit=transfer.debit_id)
    transfer.credit.reconcile(key)


def demo(remote: Receiver) -> None:
    remote.timeout = "credit"
    pending = send(100)
    pending.refresh_from_db()
    print("Lost credit reply. Can refund?", pending.refund.can_proceed())
    confirm_credit(pending)
    print("Verified by destination:", pending.state)
    remote.timeout = None
    remote.decline = "credit"
    rejected = send(50)
    print("Confirmed rejection:", rejected.state)


if __name__ == "__main__":
    run(__package__, demo)
