from django.db import models

from django_fsm import FSMField

from .services import post_webhook


class OrderPaid(models.Model):
    """One independently recoverable delivery per destination and event."""

    state = FSMField(default="pending", persistent=True)
    event = models.CharField(max_length=100)
    destination = models.CharField(max_length=30)

    class Meta:
        unique_together = ("event", "destination")

    @state.transition(source="pending", target="sent")
    def send(self):
        post_webhook(self.destination, self.send.key, event=self.event)
