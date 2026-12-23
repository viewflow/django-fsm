"""Scan the single room. A missing webhook never authorizes another Start."""

import time

from django_fsm import ConcurrentTransition, RecoveryConflict

from .models import ACTIVE, Recording


def advance(row):
    if row.state == "new":
        if not row.state_key:
            row.start()
            return
        # Events can arrive before the RPC returns, or while this worker is down.
        event = row.events.filter(
            key=row.state_key, kind__in=["Started", "Finished", "Failed"]
        ).first()
        if event:
            row.egress_id = event.egress_id
            row.start.reconcile(row.state_key)
            row.events.create(kind="Recovered", egress_id=row.egress_id)
        return

    end = row.events.filter(
        egress_id=row.egress_id, kind__in=["Finished", "Failed"]
    ).first()
    if row.state == "recording":
        if end:
            if row.state_key:
                row.stop.reconcile(row.state_key)
            else:
                row.ended()
        elif row.stop_requested and not row.state_key:
            row.stop()
    elif row.state == "processing" and end:
        if end.kind == "Failed":
            row.fail()
        elif row.has_video():
            row.finish()


def run():
    while True:
        row = Recording.objects.filter(state__in=ACTIVE).first()
        if row:
            try:
                advance(row)
            except (ConcurrentTransition, RecoveryConflict):
                pass  # Another worker already advanced the row.
            except Exception as exc:
                row.events.create(kind="Error", detail=str(exc))
                raise
        time.sleep(0.5)
