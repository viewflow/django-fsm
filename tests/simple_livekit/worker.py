"""Read durable callbacks first, then ask LiveKit when evidence is missing."""

import asyncio
import logging
import time
from datetime import timedelta

from aiohttp import ClientError
from django.utils import timezone
from django_fsm import ConcurrentTransition, RecoveryConflict
from livekit import api

from . import services
from .models import ACTIVE, Event, Recording

INTERVAL = 5
RPC_ERRORS = (api.ServerError, ClientError, TimeoutError)


def check(row: Recording) -> services.Status | None:
    info = asyncio.run(services.lookup(row.output, row.egress_id))
    kind = info.kind if info else "Missing"
    if row.last_status() != kind:
        row.events.create(
            kind=kind,
            key=row.start_key,
            egress_id=info.egress_id if info else row.egress_id or "",
            detail=(info.detail if info else "") or "Verified with ListEgress",
        )
    return info


def abandon(row: Recording) -> bool:
    """Require an operator decision AND a fresh check before freeing the room."""
    if not row.can_abandon():
        return False
    info = check(row)
    if info and info.kind not in services.TERMINAL:
        return False
    if (
        row.has_video()
        and row.events.filter(kind__in=("Finished", "Interrupted")).exists()
    ):
        return False
    if row.state_key:
        method = row.start if row.state_transition == "start" else row.stop
        method.reconcile(row.state_key, via=row.fail)
    else:
        row.fail()
    row.events.create(kind="Abandoned")
    return True


def advance(row: Recording, *, poll: bool = True) -> None:
    if row.state == "new":
        key = row.state_key
        if not key:
            try:
                row.start()
            except api.ServerError as exc:
                # A timeout or "no response from servers" is ambiguous.
                if exc.code not in (
                    "invalid_argument",
                    "permission_denied",
                    "unauthenticated",
                    "not_found",
                ):
                    raise
                row.refresh_from_db()
                if not row.state_key or row.state_transition != "start":
                    return
                row.start.reconcile(row.state_key, via=row.fail)
                row.events.create(kind="Failed", detail=exc.message)
            return
        event: Event | services.Status | None = (
            row.events.filter(key=key, kind__in=services.OBSERVATIONS)
            .exclude(egress_id="")
            .first()
        )
        if not event and poll:
            event = check(row)
        if event:
            row.egress_id = event.egress_id
            row.start.reconcile(key)
            row.events.create(kind="Recovered", egress_id=row.egress_id)
        return

    end: Event | services.Status | None = row.events.filter(
        egress_id=row.egress_id, kind__in=services.TERMINAL
    ).first()
    info = check(row) if not end and poll else None
    if info and info.kind in services.TERMINAL:
        end = info

    if row.state == "recording":
        if end:
            if row.state_key:
                row.stop.reconcile(row.state_key)
            else:
                row.ended()
        elif row.stop_requested:
            if not row.state_key and row.is_live():
                row.stop()
            elif row.state_key and info and info.kind == "Started":
                cutoff = timezone.now() - timedelta(seconds=INTERVAL)
                if not row.events.filter(kind="Stop", created__gt=cutoff).exists():
                    row.stop.retry(row.state_key)
    elif row.state == "processing" and end:
        if end.kind == "Failed":
            row.fail()
        elif row.has_video():
            if end.kind == "Interrupted":
                row.interrupted()
            else:
                row.finish()


def run() -> None:
    next_poll = 0.0
    while True:
        row = Recording.objects.filter(state__in=ACTIVE).first()
        if row:
            poll = time.monotonic() >= next_poll
            try:
                advance(row, poll=poll)
            except (ConcurrentTransition, RecoveryConflict):
                pass
            except RPC_ERRORS as exc:
                # Leave the claim intact. Only a verified active Stop may retry.
                logging.warning("LiveKit: %s", exc)
                row.events.get_or_create(
                    kind="Error", detail=str(exc) or "LiveKit timed out"
                )
            if poll:
                next_poll = time.monotonic() + INTERVAL
        time.sleep(0.5)
