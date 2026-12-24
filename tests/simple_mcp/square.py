"""Square Sandbox only. No SDK retries and no production URL override."""

import os
from urllib.parse import quote

import httpx
from django.conf import settings

from . import simulator


class Unverified(Exception):
    """A missing, ambiguous or inconsistent result is never permission to retry."""

    def __init__(self, status: int | None = None):
        self.status = status


class AccessDenied(Unverified):
    """Square denied access to this particular request."""


class Refused(Exception):
    """Square explicitly refused the original refund submission."""


# Only documented refusals for this POST. Other 4xx responses (including
# idempotency conflicts) may refer to an existing refund.
REFUSALS = {
    "GENERIC_DECLINE",
    "PAYMENT_NOT_REFUNDABLE",
    "PAYMENT_NOT_REFUNDABLE_DUE_TO_DISPUTE",
    "REFUND_AMOUNT_INVALID",
    "REFUND_DECLINED",
    "REFUND_ERROR_PAYMENT_NEEDS_COMPLETION",
    "UNSUPPORTED_COUNTRY",
    "UNSUPPORTED_CURRENCY",
}
ACCESS_ERRORS = {
    400: {"INSUFFICIENT_PERMISSIONS_FOR_REFUND"},
    401: {
        "UNAUTHORIZED",
        "ACCESS_TOKEN_EXPIRED",
        "ACCESS_TOKEN_REVOKED",
        "CLIENT_DISABLED",
    },
    403: {"FORBIDDEN", "INSUFFICIENT_SCOPES"},
}


def only_errors(data: object, codes: set[str]) -> bool:
    if (
        not isinstance(data, dict)
        or data.get("refund") is not None
        or data.get("payment") is not None
    ):
        return False
    errors = data.get("errors")
    if not isinstance(errors, list) or not errors:
        return False
    return all(
        isinstance(error, dict) and error.get("code") in codes for error in errors
    )


def call(path: str, body: dict | None = None) -> dict:
    from .models import Call

    method = "POST" if body else "GET"
    status = None
    route = path.split("/")[0] + ("/:id" if "/" in path else "")
    entry = Call.objects.create(route=f"{method} /v2/{route}")
    try:
        if settings.SANDBOX:
            response = httpx.request(
                method,
                f"https://connect.squareupsandbox.com/v2/{path}",
                headers={
                    "Authorization": "Bearer " + os.environ["SQUARE_SANDBOX_TOKEN"],
                    "Square-Version": "2026-12-16",
                },
                json=body,
                timeout=12,
                follow_redirects=False,
            )
            status = response.status_code
            entry.outcome = str(status)
            result = response.json()
            if status in ACCESS_ERRORS and only_errors(result, ACCESS_ERRORS[status]):
                raise AccessDenied(status)
            if (
                method == "POST"
                and path == "refunds"
                and status == 400
                and only_errors(result, REFUSALS)
            ):
                raise Refused
            response.raise_for_status()
        else:
            result = simulator.request(path, body)
            entry.outcome = "200"
        item = result["payment" if path.startswith("payments") else "refund"]
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not item["id"]
        ):
            raise Unverified
        return item
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise Unverified(status) from None
    finally:
        entry.save(update_fields=["outcome"])


def payment(key: str) -> str:
    amount = {"amount": 5000, "currency": "USD"}
    item = call(
        "payments",
        {
            "idempotency_key": key,
            "source_id": "cnon:card-nonce-ok",
            "amount_money": amount,
            "autocomplete": True,
        },
    )
    if item.get("status") != "COMPLETED" or item.get("amount_money") != amount:
        raise Unverified
    return item["id"]


def verified(item: dict, payload: dict) -> dict:
    if any(item.get(k) != v for k, v in payload.items()) or item.get("status") not in (
        "PENDING",
        "COMPLETED",
        "REJECTED",
        "FAILED",
    ):
        raise Unverified
    return item


def submit(key: str, payload: dict) -> dict:
    return verified(call("refunds", {"idempotency_key": key, **payload}), payload)


def refunds(payment_id: str) -> list[dict]:
    item = call("payments/" + quote(payment_id, safe=""))
    ids = item.get("refund_ids", [])
    if (
        item["id"] != payment_id
        or not isinstance(ids, list)
        or not all(isinstance(value, str) and value for value in ids)
    ):
        raise Unverified
    items = [read(refund_id) for refund_id in ids]
    if any(refund.get("payment_id") != payment_id for refund in items):
        raise Unverified
    return items


def read(refund_id: str, payload: dict | None = None) -> dict:
    item = call("refunds/" + quote(refund_id, safe=""))
    if item["id"] != refund_id:
        raise Unverified
    return verified(item, payload) if payload else item


def lookup(payload: dict) -> dict:
    matches = [
        item
        for item in refunds(payload["payment_id"])
        if item.get("reason") == payload["reason"]
    ]
    if len(matches) != 1:
        raise Unverified
    return verified(matches[0], payload)
