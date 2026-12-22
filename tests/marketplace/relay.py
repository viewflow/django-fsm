"""Scan committed events on the write database, independently of order workers."""

from __future__ import annotations

from django_fsm import ConcurrentTransition

from .inbox import Inbox, Rejected
from .models import OutboxEvent, earlier_pending


def send(event: OutboxEvent, inbox: Inbox) -> None:
    try:
        if event.state_key is None:
            event.deliver(inbox)
        else:
            event.deliver.retry(event.state_key, inbox)
    except Rejected:
        key = event.state_key
        if key is None:
            raise
        event.deliver.reconcile(key, via=event.reject)


def relay(
    inbox: Inbox, *, restart: bool = False, using: str = "default", limit: int = 100
) -> None:
    """Run one batch. Use restart only after the previous senders have stopped."""
    # Filter before LIMIT so blocked orders cannot fill the batch. The guard
    # enforces the same rule at claim time even on a direct call to deliver().
    heads = (
        OutboxEvent.objects.using(using)
        .filter(~earlier_pending())
        .order_by("version", "pk")
    )
    batches = []
    if restart:
        batches.append(heads.filter(state="pending", state_key__isnull=False))
    # Lazy querysets let the second scan see the result of recovery.
    batches.append(heads.filter(OutboxEvent.state.ready("pending"))[:limit])
    for batch in batches:
        for event in batch:
            try:
                send(event, inbox)
            except (ConcurrentTransition, TimeoutError):
                continue
