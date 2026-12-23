"""The room has a single camera publisher. Each Start gets its own callback."""

import os
from datetime import timedelta

from django.conf import settings
from livekit import api

ROOM = "studio"
IDENTITY = "camera"


def camera_token():
    return (
        api.AccessToken()
        .with_identity(IDENTITY)
        .with_grants(api.VideoGrants(room_join=True, room=ROOM, can_subscribe=False))
        .with_ttl(timedelta(minutes=10))
        .to_jwt()
    )


def filename(pk, key):
    return str(settings.OUTPUT / f"{pk}-{key}.mp4")


async def start(pk, key):
    async with api.LiveKitAPI() as client:
        info = await client.egress.start_participant_egress(
            api.ParticipantEgressRequest(
                room_name=ROOM,
                identity=IDENTITY,
                file_outputs=[
                    api.EncodedFileOutput(
                        filepath=filename(pk, key), disable_manifest=True
                    )
                ],
                webhooks=[
                    api.WebhookConfig(
                        url=f"http://web:8000/events/{pk}/{key}/",
                        signing_key=os.environ["LIVEKIT_API_KEY"],
                    )
                ],
            )
        )
        return info.egress_id


async def stop(egress_id):
    async with api.LiveKitAPI() as client:
        await client.egress.stop_egress(api.StopEgressRequest(egress_id=egress_id))


def verified_event(body, token, pk, key):
    event = api.WebhookReceiver(api.TokenVerifier()).receive(body, token)
    info = event.egress_info
    # The URL isn't signed. Match the request inside the signed payload too.
    if not (
        event.id
        and info.egress_id
        and info.room_name == ROOM
        and info.participant.identity == IDENTITY
        and any(f.filepath == filename(pk, key) for f in info.participant.file_outputs)
    ):
        raise ValueError("Wrong recording or operation")
    if event.event == "egress_started":
        kind = "Started"
    elif event.event == "egress_ended":
        if info.status == api.EGRESS_COMPLETE:
            kind = "Finished"
        elif info.status in (
            api.EGRESS_ABORTED,
            api.EGRESS_FAILED,
            api.EGRESS_LIMIT_REACHED,
        ):
            kind = "Failed"
        else:
            return None
    else:
        return None
    return dict(uid=event.id, kind=kind, egress_id=info.egress_id, detail=info.error)
