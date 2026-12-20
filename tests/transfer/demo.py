"""python -m tests.transfer.demo"""

from tests.example_support import Declined, run


def send(amount, remote):
    from .models import Transfer

    transfer = Transfer.objects.create(amount=amount)
    transfer.debit(remote.endpoint("debit"))
    try:
        transfer.credit(remote.endpoint("credit"))
    except TimeoutError:
        return transfer  # The destination may already have credited the account.
    except Declined as refusal:
        transfer.credit.reconcile(refusal.key, via=transfer.reject)
        transfer.refund(remote.endpoint("refund"))
    return transfer


def verify_credit(transfer, remote):
    key = transfer.state_key
    remote.verify("credit", key, amount=transfer.amount, debit=transfer.debit_id)
    transfer.credit.reconcile(key)


def demo(remote):
    remote.timeout = "credit"
    pending = send(100, remote)
    pending.refresh_from_db()
    print("Lost credit reply. Can refund?", pending.refund.can_proceed())
    verify_credit(pending, remote)
    print("Verified by destination:", pending.state)
    remote.timeout = None
    remote.decline = "credit"
    rejected = send(50, remote)
    print("Confirmed rejection:", rejected.state)


if __name__ == "__main__":
    run(__package__, demo)
