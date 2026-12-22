from __future__ import annotations

from django.db import models

from django_fsm import FSMField

from .services import post_webhook


class OrderPaid(models.Model):
    """One independently recoverable delivery per destination and event."""

    state_key: str | None
    state = FSMField(default="pending", durable=True)
    event: models.CharField[str, str] = models.CharField(max_length=100)
    destination: models.CharField[str, str] = models.CharField(max_length=30)

    class Meta:
        unique_together = ("event", "destination")

    @state.transition(source="pending", target="sent", inputs=["event", "destination"])
    def send(self) -> None:
        post_webhook(self.destination, self.send.key, event=self.event)
