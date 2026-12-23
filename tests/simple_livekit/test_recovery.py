"""Exercise real SQLite claims and signed callbacks without a LiveKit server."""

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from unittest.mock import patch
from uuid import uuid4

import django
from django.db import connection
from django.test import TransactionTestCase
from google.protobuf.json_format import MessageToJson
from livekit import api

if __name__ == "__main__":
    django.setup()

from django_fsm import ConcurrentTransition

from . import services
from .models import Recording
from .worker import advance


def starts():
    return Path(connection.settings_dict["NAME"]).with_suffix(".starts")


async def accept(pk, key):
    # Deliberately no deduplication. Every external call creates another egress.
    egress_id = "EG_" + uuid4().hex
    with starts().open("a") as log:
        print(pk, key, egress_id, file=log)
    return egress_id


if __name__ == "__main__":
    services.start = accept
    advance(Recording.objects.get())


class StudioTests(TransactionTestCase):
    def setUp(self):
        self.enterContext(self.settings(OUTPUT=starts().parent))
        self.enterContext(
            patch.dict(os.environ, LIVEKIT_API_KEY="test", LIVEKIT_API_SECRET="x" * 40)
        )
        self.enterContext(patch.object(services, "start", accept))
        self.addCleanup(starts().unlink, missing_ok=True)
        self.row = Recording.objects.create()

    def step(self):
        self.row.refresh_from_db()
        advance(self.row)
        self.row.refresh_from_db()

    def crash(self):
        Recording.objects.update(crash=True)
        result = subprocess.run(
            [sys.executable, "-m", "tests.simple_livekit.test_recovery"],
            env={**os.environ, "RECORDING_DB": str(connection.settings_dict["NAME"])},
            timeout=20,
        )
        self.assertEqual(result.returncode, 17)
        self.row.refresh_from_db()
        self.assertEqual(
            (self.row.state, self.row.state_version, self.row.state_transition),
            ("new", 1, "start"),
        )
        self.assertIsNone(self.row.egress_id)

    def notify(
        self,
        status=api.EGRESS_ACTIVE,
        *,
        uid=None,
        wrong_key=False,
        tamper=False,
        egress=None,
    ):
        pk, key, accepted_id = starts().read_text().splitlines()[0].split()
        info = api.EgressInfo(
            room_name=services.ROOM,
            egress_id=egress or accepted_id,
            status=status,
            participant=api.ParticipantEgressRequest(
                identity=services.IDENTITY,
                file_outputs=[
                    api.EncodedFileOutput(
                        filepath=services.filename(pk, "other" if wrong_key else key)
                    )
                ],
            ),
        )
        body = MessageToJson(
            api.WebhookEvent(
                id=uid or str(uuid4()),
                egress_info=info,
                event=(
                    "egress_started" if status == api.EGRESS_ACTIVE else "egress_ended"
                ),
            )
        )
        digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
        token = api.AccessToken().with_sha256(digest).to_jwt()
        response = self.client.post(
            f"/events/{pk}/{key}/",
            body + (" " if tamper else ""),
            content_type="application/webhook+json",
            HTTP_AUTHORIZATION=token,
        )
        self.assertEqual(response.status_code, 401 if wrong_key or tamper else 204)

    def test_crash_before_saving_id_then_stop_and_play(self):
        self.crash()
        key = self.row.state_key
        self.notify(uid="early")
        self.notify(uid="early")
        self.step()
        pk, sent, accepted = starts().read_text().split()
        self.assertEqual(
            (pk, sent, accepted), (str(self.row.pk), key, self.row.egress_id)
        )
        self.assertEqual(
            (self.row.state, self.row.state_version, self.row.state_key),
            ("recording", 2, None),
        )
        self.assertEqual(self.row.events.filter(kind="Started").count(), 1)
        self.client.post("/actions/stop/", {"id": self.row.pk})
        with patch.object(services, "stop") as stop:
            self.step()
            stop.assert_awaited_once_with(accepted)
        self.notify(api.EGRESS_COMPLETE)
        self.step()
        url = f"/video/{pk}/"
        self.assertEqual(self.row.state, "processing")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.row.output.write_bytes(b"original video")
        self.step()
        self.assertEqual(self.row.state, "ready")
        self.assertEqual(
            b"".join(self.client.get(url).streaming_content), b"original video"
        )
        self.row.output.unlink()
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_missing_or_invalid_event_never_resends_start(self):
        self.crash()
        self.notify(wrong_key=True)
        self.notify(tamper=True)
        for _ in range(3):
            self.assertEqual(self.client.post("/actions/start/").status_code, 409)
            self.step()
        self.assertEqual(self.row.state_version, 1)
        self.assertTrue(self.row.state_key)
        self.assertEqual(len(starts().read_text().splitlines()), 1)

    def test_two_workers_and_early_callback(self):
        claimed, release = Event(), Event()

        async def paused(pk, key):
            result = await accept(pk, key)
            claimed.set()
            assert release.wait(10)
            return result

        def run():
            try:
                advance(Recording.objects.get())
            finally:
                connection.close()

        with patch.object(services, "start", paused), ThreadPoolExecutor(1) as pool:
            worker = pool.submit(run)
            try:
                self.assertTrue(claimed.wait(10))
                with self.assertRaises(ConcurrentTransition):
                    advance(self.row)
                self.assertEqual(self.client.post("/actions/start/").status_code, 409)
                self.notify()
            finally:
                release.set()
            worker.result(timeout=10)
        self.row.refresh_from_db()
        self.assertEqual(self.row.state, "recording")
        self.assertEqual(len(starts().read_text().splitlines()), 1)

    def test_out_of_band_end_cannot_affect_the_next_recording(self):
        self.step()
        self.notify(api.EGRESS_COMPLETE, egress="EG_wrong")
        self.step()
        self.assertEqual(self.row.state, "recording")
        self.notify(api.EGRESS_COMPLETE, uid="end")
        self.row.output.write_bytes(b"finished")
        self.step()
        self.step()
        self.assertEqual(self.row.state, "ready")
        self.assertFalse(self.row.events.filter(kind="Stop").exists())
        self.assertEqual(self.client.post("/actions/start/").status_code, 204)
        other = Recording.objects.last()
        advance(other)
        self.notify(api.EGRESS_COMPLETE, uid="end")
        self.notify(api.EGRESS_FAILED)
        self.notify()
        advance(other)
        other.refresh_from_db()
        self.row.refresh_from_db()
        self.assertEqual((self.row.state, other.state), ("ready", "recording"))

    def test_failure_before_started_recovers_id_and_frees_room(self):
        self.crash()
        self.notify(api.EGRESS_FAILED)
        for _ in range(3):
            self.step()
        self.assertEqual(self.row.state, "failed")
        self.assertEqual(self.client.post("/actions/start/").status_code, 204)
        self.assertEqual(len(starts().read_text().splitlines()), 1)

    def test_stop_reply_lost_waits_for_the_matching_end(self):
        self.step()
        self.client.post("/actions/stop/", {"id": self.row.pk})
        with patch.object(services, "stop", side_effect=TimeoutError) as stop:
            with self.assertRaises(TimeoutError):
                self.step()
            self.step()
            self.assertEqual(self.row.state_transition, "stop")
            self.notify(api.EGRESS_COMPLETE)
            self.step()
            stop.assert_awaited_once_with(self.row.egress_id)
        self.assertEqual(self.row.state, "processing")
        self.assertIsNone(self.row.state_key)
        self.row.output.touch()
        self.step()
        self.assertEqual(self.row.state, "processing")
        self.assertFalse(self.client.get("/status/").json()["videos"])
