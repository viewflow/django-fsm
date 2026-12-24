"""The two clients run this same server with the support queue's permissions."""

import os
from typing import Any

import django
from asgiref.sync import sync_to_async
from mcp.server.fastmcp import FastMCP

from django_fsm import ConcurrentTransition, RecoveryConflict

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.simple_mcp.settings")
django.setup()

from . import square
from .models import Request

mcp = FastMCP("Support desk", log_level="WARNING")


def describe(row: Request) -> dict[str, Any]:
    return {
        "request_id": row.pk,
        "state": "unverified" if row.state_key else row.state,
        "amount_cents": row.amount,
        "refund_id": row.refund_id,
    }


@sync_to_async
def operate(action: str, request_id: str = "") -> dict[str, Any]:
    # No agent-supplied amount, payment, key or access scope.
    cases = Request.objects.filter(queue="support")
    if action == "list":
        return {
            "requests": [
                describe(row)
                for row in cases.filter(state__in=["approved", "submitted"])
            ]
        }
    row = cases.filter(pk=request_id).first()
    if row is None:
        return {"error": "Case unavailable"}
    try:
        if action == "submit" and row.state == "approved" and not row.state_key:
            try:
                status = row.submit()
            except square.AccessDenied:
                assert row.state_key is not None
                row.submit.reconcile(row.state_key, via=row.release)
                raise
            except square.Refused:
                assert row.state_key is not None
                row.submit.reconcile(row.state_key, via=row.reject)
            else:
                row.settle(status)
        elif action == "recover":
            row.recover()
    except square.AccessDenied:
        # Only a denied submission releases its claim. A denied lookup proves
        # nothing about the original POST.
        return {**describe(row), "error": "square_access_denied"}
    except (ConcurrentTransition, RecoveryConflict, square.Unverified):
        # Discard any results still in memory after a failed conditional write.
        row = cases.get(pk=request_id)
    return describe(row)


@mcp.tool()
async def list_pending_requests() -> dict[str, Any]:
    """Find approved, unverified and submitted cases in the support queue."""
    return await operate("list")


@mcp.tool()
async def get_refund_status(request_id: str) -> dict[str, Any]:
    """Read the last recorded outcome of this case."""
    return await operate("status", request_id)


@mcp.tool()
async def submit_refund(request_id: str) -> dict[str, Any]:
    """Submit an approved request once. Repeated calls return its recorded state."""
    return await operate("submit", request_id)


@mcp.tool()
async def recover_refund(request_id: str) -> dict[str, Any]:
    """Verify an unverified or submitted refund at the provider without resending."""
    return await operate("recover", request_id)


if __name__ == "__main__":
    mcp.run(transport="stdio")
