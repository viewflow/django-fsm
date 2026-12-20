from django.db import models

from django_fsm import FSMField

from .services import run_check


class OrderReview(models.Model):
    state = FSMField(default="pending", persistent=True)
    required = {"fraud", "inventory", "details"}

    def all_passed(self):
        passed = self.checks.filter(state="passed").values_list("service", flat=True)
        return set(passed) == self.required

    @state.transition(source="pending", target="approved", conditions=[all_passed])
    def approve(self):
        pass


class Check(models.Model):
    state = FSMField(default="pending", persistent=True)
    review = models.ForeignKey(
        OrderReview, on_delete=models.CASCADE, related_name="checks"
    )
    service = models.CharField(max_length=30)

    class Meta:
        unique_together = ("review", "service")

    @state.transition(source="pending", target="passed")
    def validate(self):
        # The adapter must verify a pass. A missing reply leaves the claim open.
        run_check(self.service, self.validate.key, order=self.review_id)

    @state.transition(source="pending", target="failed")
    def reject(self):
        pass
