"""python -m tests.order_validation.demo"""

from django.db import transaction
from tests.example_support import Declined, run


@transaction.atomic
def start_review():
    from .models import OrderReview

    review = OrderReview.objects.create()
    for service in sorted(review.required):
        review.checks.create(service=service)
    return review


def run_checks(review, remote):
    from .models import Check

    for check in review.checks.filter(Check.state.ready("pending")).order_by("service"):
        try:
            check.validate(remote.endpoint(check.service))
        except TimeoutError:
            continue  # Other checks can finish while this reply is missing.
        except Declined as refusal:
            check.validate.reconcile(refusal.key, via=check.reject)


def confirm(check, key, remote):
    remote.verify(check.service, key, order=check.review_id)
    check.validate.reconcile(key)


def demo(remote):
    review = start_review()
    remote.timeout = "fraud"
    run_checks(review, remote)
    print(
        "While fraud reply is missing:",
        list(review.checks.order_by("service").values_list("service", "state")),
    )
    fraud = review.checks.get(service="fraud")
    confirm(fraud, fraud.state_key, remote)
    if review.approve.can_proceed():
        review.approve()
    print("After verified reply:", review.state)


if __name__ == "__main__":
    run(__package__, demo)
