"""python -m tests.order_validation.demo"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import transaction
from tests.example_support import Declined, Receiver, run

from .services import verify_check

if TYPE_CHECKING:
    from .models import Check, OrderReview


@transaction.atomic
def start_review() -> OrderReview:
    from .models import OrderReview

    review = OrderReview.objects.create()
    for service in sorted(review.required):
        review.checks.create(service=service)
    return review


def run_checks(review: OrderReview) -> None:
    from .models import Check

    for check in review.checks.filter(Check.state.ready("pending")).order_by("service"):
        try:
            check.validate()
        except TimeoutError:
            continue  # Other checks can finish while this reply is missing.
        except Declined as refusal:
            check.validate.reconcile(refusal.key, via=check.reject)


def confirm(check: Check, key: str) -> None:
    verify_check(check.service, key, order=check.review_id)
    check.validate.reconcile(key)


def demo(remote: Receiver) -> None:
    review = start_review()
    remote.timeout = "fraud"
    run_checks(review)
    print(
        "While fraud reply is missing:",
        list(review.checks.order_by("service").values_list("service", "state")),
    )
    fraud = review.checks.get(service="fraud")
    assert fraud.state_key is not None
    confirm(fraud, fraud.state_key)
    if review.approve.can_proceed():
        review.approve()
    print("After verified reply:", review.state)


if __name__ == "__main__":
    run(__package__, demo)
