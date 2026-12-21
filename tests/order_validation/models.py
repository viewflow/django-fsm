from django.db import models

from django_fsm import FSMField

from .services import run_check


class OrderReview(models.Model):
    state = FSMField(default="pending", durable=True)
    required = {"fraud", "inventory", "details"}

    def passing_review(self):
        # Each required service has at most one row for this review.
        return (
            self.checks.filter(service__in=self.required, state="passed")
            .values("review_id")
            .annotate(passed=models.Count("pk"))
            .filter(passed=len(self.required))
        )

    def all_passed(self):
        return self.passing_review().exists()

    def still_passed(self):
        return models.Exists(self.passing_review())

    @state.transition(
        source="pending",
        target="approved",
        conditions=[all_passed],
        guards=[still_passed],
    )
    def approve(self):
        pass


class Check(models.Model):
    state = FSMField(default="pending", durable=True)
    review = models.ForeignKey(
        OrderReview, on_delete=models.CASCADE, related_name="checks"
    )
    service = models.CharField(max_length=30)

    class Meta:
        unique_together = ("review", "service")

    @state.transition(
        source="pending", target="passed", inputs=["service", "review_id"]
    )
    def validate(self):
        # The adapter must verify a pass. A missing reply leaves the claim open.
        run_check(self.service, self.validate.key, order=self.review_id)

    @state.transition(source="pending", target="failed")
    def reject(self):
        pass
