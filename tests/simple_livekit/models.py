from __future__ import annotations

import asyncio
import os
from datetime import timedelta
from functools import cached_property
from pathlib import Path

from django.db import models
from django.utils import timezone
from django_fsm import FSMField

from . import services

ACTIVE = ("new", "recording", "processing")
PLAYABLE = ("ready", "partial")


class Recording(models.Model):
    state_key: str | None
    state_transition: str | None
    state_version: int
    events: models.Manager[Event]
    room: models.CharField[str, str] = models.CharField(
        max_length=40, default=services.ROOM
    )
    state = FSMField(default="new", durable=True)
    egress_id: models.CharField[str | None, str | None] = models.CharField(
        max_length=100, null=True, unique=True
    )
    crash = models.BooleanField(default=False)
    stop_requested = models.BooleanField(default=False)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["room"],
                condition=models.Q(state__in=ACTIVE),
                name="one_active_per_room",
            )
        ]

    @state.transition(source="new", target="recording", results=["egress_id"])
    def start(self) -> None:
        key = self.start.key
        self.events.create(kind="Start", key=key)
        self.egress_id = asyncio.run(services.start(self.pk, key))
        if self.crash:
            os._exit(17)  # LiveKit accepted Start. Django has yet to commit the ID.

    @state.transition(source="recording", target="processing")
    def stop(self) -> None:
        assert self.egress_id
        self.events.create(kind="Stop", key=self.stop.key)
        asyncio.run(services.stop(self.egress_id))

    @state.transition(source="recording", target="processing")
    def ended(self) -> None:
        """LiveKit stopped the recording before we sent Stop."""

    @cached_property
    def start_key(self) -> str:
        if self.state_transition == "start" and self.state_key:
            return self.state_key
        return self.events.get(kind="Start").key

    @property
    def output(self) -> Path:
        return services.output(self.pk, self.start_key)

    def has_video(self) -> bool:
        return self.output.is_file() and self.output.stat().st_size > 0

    def last_status(self) -> str | None:
        events = self.events.filter(kind__in=services.OBSERVATIONS)
        if self.egress_id:
            events = events.filter(egress_id=self.egress_id)
        return events.order_by("-pk").values_list("kind", flat=True).first()

    def is_live(self) -> bool:
        events = self.events.filter(egress_id=self.egress_id)
        return (
            self.last_status() == "Started"
            and not events.filter(kind__in=["Ending", *services.TERMINAL]).exists()
        )

    def can_abandon(self) -> bool:
        # Give the last RPC and file write time to settle before manual review.
        cutoff = timezone.now() - timedelta(seconds=services.TIMEOUT)
        return (
            self.state in ACTIVE
            and (self.state != "new" or bool(self.state_key))
            and self.last_status() in ("Missing", "Finished", "Interrupted")
            and not self.events.filter(
                kind__in=["Start", "Stop", "Finished", "Interrupted"],
                created__gt=cutoff,
            ).exists()
        )

    @state.transition(source="processing", target="ready", conditions=[has_video])
    def finish(self) -> None:
        pass

    @state.transition(source="processing", target="partial", conditions=[has_video])
    def interrupted(self) -> None:
        pass

    @state.transition(source=ACTIVE, target="failed")
    def fail(self) -> None:
        pass


class Event(models.Model):
    recording: models.ForeignKey[Recording, Recording] = models.ForeignKey(
        Recording, on_delete=models.CASCADE, related_name="events"
    )
    created = models.DateTimeField(auto_now_add=True)
    uid: models.CharField[str | None, str | None] = models.CharField(
        max_length=100, unique=True, null=True
    )
    kind: models.CharField[str, str] = models.CharField(max_length=32)
    key: models.CharField[str, str] = models.CharField(max_length=32, blank=True)
    egress_id: models.CharField[str, str] = models.CharField(max_length=100, blank=True)
    detail: models.TextField[str, str] = models.TextField(blank=True)
