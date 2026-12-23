"""One publisher. Correlate both callbacks and polling with the original file."""

import asyncio
import os
from datetime import timedelta
from pathlib import Path
from typing import NamedTuple

from django.conf import settings
from livekit import api

ROOM = "studio"
IDENTITY = "camera"
TIMEOUT = 30
TERMINAL = ("Finished", "Interrupted", "Failed")
STATES = {
    api.EGRESS_STARTING: "Starting",
    api.EGRESS_ACTIVE: "Started",
    api.EGRESS_ENDING: "Ending",
    api.EGRESS_COMPLETE: "Finished",
    api.EGRESS_LIMIT_REACHED: "Finished",
    api.EGRESS_ABORTED: "Failed",
    api.EGRESS_FAILED: "Failed",
}
OBSERVATIONS = (*STATES.values(), "Interrupted", "Unknown", "Missing")


class Status(NamedTuple):
    egress_id: str
    kind: str
    detail: str


def camera_token() -> str:
    return (
        api.AccessToken()
        .with_identity(IDENTITY)
        .with_grants(api.VideoGrants(room_join=True, room=ROOM, can_subscribe=False))
        .with_ttl(timedelta(minutes=10))
        .to_jwt()
    )


def output(pk: int, key: str) -> Path:
    return settings.OUTPUT / f"{pk}-{key}.mp4"


async def start(pk: int, key: str) -> str:
    request = api.ParticipantEgressRequest(
        room_name=ROOM,
        identity=IDENTITY,
        file_outputs=[
            api.EncodedFileOutput(filepath=str(output(pk, key)), disable_manifest=True)
        ],
        webhooks=[
            api.WebhookConfig(
                url=f"http://web:8000/events/{pk}/{key}/",
                signing_key=os.environ["LIVEKIT_API_KEY"],
            )
        ],
    )
    async with asyncio.timeout(TIMEOUT), api.LiveKitAPI(failover=False) as client:
        info = await client.egress.start_participant_egress(request)
        return info.egress_id


async def stop(egress_id: str) -> None:
    async with asyncio.timeout(TIMEOUT), api.LiveKitAPI(failover=False) as client:
        await client.egress.stop_egress(api.StopEgressRequest(egress_id=egress_id))


def matches(info: api.EgressInfo, path: Path) -> bool:
    return bool(
        info.egress_id
        and info.room_name == ROOM
        and info.participant.identity == IDENTITY
        and any(f.filepath == str(path) for f in info.participant.file_outputs)
    )


def status(info: api.EgressInfo, path: Path) -> Status:
    kind = STATES.get(info.status, "Unknown")
    # Egress can finalize a partial MP4 while shutting down and still report failure.
    if kind == "Failed" and any(
        file.size and file.duration and file.filename == str(path)
        for file in info.file_results
    ):
        kind = "Interrupted"
    return Status(info.egress_id, kind, info.error)


async def lookup(path: Path, egress_id: str | None) -> Status | None:
    # Include recently completed jobs. An empty result is not proof of failure.
    async with asyncio.timeout(TIMEOUT), api.LiveKitAPI(failover=False) as client:
        response = await client.egress.list_egress(
            api.ListEgressRequest(room_name=ROOM)
        )
    for info in response.items:
        if matches(info, path) and (not egress_id or info.egress_id == egress_id):
            return status(info, path)
    return None


def verified_event(
    body: str, token: str, pk: int, key: str
) -> tuple[str, Status] | None:
    event = api.WebhookReceiver(api.TokenVerifier()).receive(body, token)
    if event.event not in ("egress_started", "egress_updated", "egress_ended"):
        return None
    # The URL isn't signed. Match the request inside the signed payload too.
    path = output(pk, key)
    if not event.id or not matches(event.egress_info, path):
        raise ValueError("Wrong recording or operation")
    return event.id, status(event.egress_info, path)
