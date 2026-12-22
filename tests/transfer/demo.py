"""python -m tests.transfer.demo"""

from tests.example_support import Declined, run

from .services import verify_credit


def send(amount):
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


def confirm_credit(transfer):
    key = transfer.state_key
    verify_credit(key, amount=transfer.amount, debit=transfer.debit_id)
    transfer.credit.reconcile(key)


def demo(remote):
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
