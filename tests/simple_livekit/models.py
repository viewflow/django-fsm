import asyncio
import os
from functools import cached_property
from pathlib import Path

from django.db import models
from django_fsm import FSMField

from . import services

ACTIVE = ("new", "recording", "processing")


class Recording(models.Model):
    room = models.CharField(max_length=40, default=services.ROOM)
    state = FSMField(default="new", durable=True)
    egress_id = models.CharField(max_length=100, null=True, unique=True)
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
    def start(self):
        key = self.start.key
        self.events.create(kind="Start", key=key)
        self.egress_id = asyncio.run(services.start(self.pk, key))
        if self.crash:
            os._exit(17)  # LiveKit accepted Start. Django has yet to commit the ID.

    @state.transition(source="recording", target="processing")
    def stop(self):
        self.events.create(kind="Stop", key=self.stop.key)
        asyncio.run(services.stop(self.egress_id))

    @state.transition(source="recording", target="processing")
    def ended(self):
        """LiveKit stopped the recording before we sent Stop."""

    @cached_property
    def output(self):
        key = self.events.get(kind="Start").key
        return Path(services.filename(self.pk, key))

    def has_video(self):
        return self.output.is_file() and self.output.stat().st_size > 0

    @state.transition(source="processing", target="ready", conditions=[has_video])
    def finish(self):
        pass

    @state.transition(source="processing", target="failed")
    def fail(self):
        pass


class Event(models.Model):
    recording = models.ForeignKey(
        Recording, on_delete=models.CASCADE, related_name="events"
    )
    created = models.DateTimeField(auto_now_add=True)
    uid = models.CharField(max_length=100, unique=True, null=True)
    kind = models.CharField(max_length=32)
    key = models.CharField(max_length=32, blank=True)
    egress_id = models.CharField(max_length=100, blank=True)
    detail = models.TextField(blank=True)
