"""Real Django writes and LiveKit SDK requests against a local Twirp service."""

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread
from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone
from google.protobuf.json_format import MessageToJson
from livekit import api

from django_fsm import ConcurrentTransition

from . import services
from .models import Recording
from .worker import advance


class LiveKit(BaseHTTPRequestHandler):
    """Lives in the parent process. Each Start really creates a new job."""

    def do_POST(self):
        remote = self.server
        method = self.path.removeprefix("/twirp/livekit.Egress/")
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if method == "StartParticipantEgress":
            req = api.ParticipantEgressRequest.FromString(body)
            remote.starts.append(req)
        elif method == "StopEgress":
            remote.stops.append(api.StopEgressRequest.FromString(body).egress_id)
        elif method == "ListEgress":
            req = api.ListEgressRequest.FromString(body)
            assert req.room_name == "studio" and not req.active
        else:
            self.send_error(404)
            return
        if remote.error:
            code, status = remote.error
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"code": code, "msg": "unavailable"}).encode())
            return
        if method == "StartParticipantEgress":
            result = api.EgressInfo(
                room_name=req.room_name,
                egress_id=f"EG_{len(remote.starts)}",
                participant=req,
                status=api.EGRESS_ACTIVE,
            )
            remote.jobs.append(result)
            remote.accepted.set()
        elif method == "StopEgress":
            result = remote.jobs[-1]
            result.status = api.EGRESS_ENDING
        else:
            result = api.ListEgressResponse(items=remote.jobs)
        if not remote.reply.wait(5):
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/protobuf")
            self.end_headers()
            self.wfile.write(result.SerializeToString())
        except BrokenPipeError:
            pass  # The timeout test cancels the client first.

    def log_message(self, *args):
        pass


class StudioTests(TransactionTestCase):
    def setUp(self):
        remote = self.remote = self.enterContext(
            ThreadingHTTPServer(("127.0.0.1", 0), LiveKit)
        )
        remote.starts, remote.stops, remote.jobs = [], [], []
        remote.error = None
        remote.accepted, remote.reply = Event(), Event()
        remote.reply.set()
        Thread(target=remote.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(remote.shutdown)
        self.addCleanup(remote.reply.set)
        output = Path(connection.settings_dict["NAME"]).parent
        self.enterContext(self.settings(OUTPUT=output))
        self.enterContext(
            patch.dict(
                os.environ,
                LIVEKIT_API_KEY="test",
                LIVEKIT_API_SECRET="x" * 40,
                LIVEKIT_URL=f"http://127.0.0.1:{remote.server_port}",
                RECORDING_DB=str(connection.settings_dict["NAME"]),
                RECORDING_OUTPUT=str(output),
                DJANGO_SETTINGS_MODULE="tests.simple_livekit.settings",
            )
        )
        self.row = Recording.objects.create()

    def step(self):
        self.row.refresh_from_db()
        advance(self.row)
        self.row.refresh_from_db()

    def crash(self):
        Recording.objects.update(crash=True)
        result = subprocess.run(
            [sys.executable, "-m", "tests.simple_livekit.demo", "worker"], timeout=15
        )
        self.assertEqual(result.returncode, 17)
        self.row.refresh_from_db()
        self.assertEqual(
            (self.row.state, self.row.state_version, self.row.state_transition),
            ("new", 1, "start"),
        )
        self.assertIsNone(self.row.egress_id)
        (req,) = self.remote.starts
        self.assertEqual(req.identity, "camera")
        self.assertEqual(req.webhooks[0].signing_key, "test")
        self.assertEqual(
            req.webhooks[0].url,
            f"http://web:8000/events/{self.row.pk}/{self.row.state_key}/",
        )
        self.assertEqual(req.file_outputs[0].filepath, str(self.row.output))

    def notify(
        self,
        status=api.EGRESS_ACTIVE,
        *,
        uid=None,
        tamper=False,
        wrong_secret=False,
        wrong_path=False,
        other_id=False,
    ):
        info = api.EgressInfo()
        info.CopyFrom(self.remote.jobs[0])
        info.status = status
        if other_id:
            info.egress_id = "wrong"
        if wrong_path:
            info.participant.file_outputs[0].filepath = "/out/other.mp4"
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
        token = (
            api.AccessToken("test", ("y" if wrong_secret else "x") * 40)
            .with_sha256(digest)
            .to_jwt()
        )
        url = self.remote.starts[0].webhooks[0].url.removeprefix("http://web:8000")
        response = self.client.post(
            url,
            body + (" " if tamper else ""),
            content_type="application/webhook+json",
            HTTP_AUTHORIZATION=token,
        )
        self.assertEqual(
            response.status_code, 401 if tamper or wrong_secret or wrong_path else 204
        )

    def start(self):
        self.step()
        self.step()  # ListEgress confirms ACTIVE.

    def stop(self):
        self.assertEqual(
            self.client.post("/actions/stop/", {"id": self.row.pk}).status_code, 204
        )

    def age(self):
        self.row.events.update(created=timezone.now() - timedelta(minutes=1))

    def release(self, **override):
        data = dict(
            id=self.row.pk,
            created=self.row.created.isoformat(),
            version=self.row.state_version,
            confirmed="true",
        )
        return self.client.post("/actions/abandon/", {**data, **override}).status_code

    def test_crash_before_saving_id_then_stop_and_play(self):
        self.crash()
        self.notify(uid="early")
        self.notify(uid="early")
        self.remote.error = ("unavailable", 503)
        self.step()  # Early signed evidence works even when ListEgress is down.
        self.assertEqual(
            (
                self.row.state,
                self.row.state_version,
                self.row.state_key,
                self.row.egress_id,
            ),
            ("recording", 2, None, "EG_1"),
        )
        self.assertEqual(self.row.events.filter(kind="Started").count(), 1)
        self.remote.error = None
        self.stop()
        self.step()
        self.assertEqual(self.remote.stops, ["EG_1"])
        self.notify(api.EGRESS_COMPLETE)
        self.step()
        url = f"/video/{self.row.pk}/"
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
        self.assertEqual(len(self.remote.starts), 1)

    def test_missing_or_invalid_event_never_resends_start(self):
        self.crash()
        self.notify(wrong_path=True)
        self.notify(tamper=True)
        self.notify(wrong_secret=True)
        job = self.remote.jobs[0]
        path = job.participant.file_outputs[0].filepath
        job.participant.file_outputs[0].filepath = "/out/another.mp4"
        for _ in range(2):
            self.assertEqual(self.client.post("/actions/start/").status_code, 409)
            self.step()
        self.assertEqual(self.row.state_version, 1)
        self.age()
        job.participant.file_outputs[0].filepath = path
        self.assertEqual(self.release(), 409)  # Redis now reports the live recording.
        self.step()
        self.assertEqual(self.row.egress_id, "EG_1")
        self.assertEqual(len(self.remote.starts), 1)

    def test_two_workers_and_early_callback(self):
        def run():
            try:
                advance(Recording.objects.get())
            finally:
                connection.close()

        self.remote.reply.clear()
        with ThreadPoolExecutor(1) as pool:
            worker = pool.submit(run)
            try:
                self.assertTrue(self.remote.accepted.wait(5))
                with self.assertRaises(ConcurrentTransition):
                    advance(self.row)
                self.assertEqual(self.client.post("/actions/start/").status_code, 409)
                self.notify()
            finally:
                self.remote.reply.set()
            worker.result(timeout=5)
        self.row.refresh_from_db()
        self.assertEqual(self.row.state, "recording")
        self.assertEqual(len(self.remote.starts), 1)

    def test_out_of_band_end_cannot_affect_the_next_recording(self):
        self.start()
        self.notify(api.EGRESS_COMPLETE, other_id=True)
        self.step()
        self.assertEqual(self.row.state, "recording")
        self.notify(api.EGRESS_COMPLETE, uid="end")
        self.row.output.write_bytes(b"finished")
        self.step()
        self.step()
        self.assertEqual(self.row.state, "ready")
        self.assertFalse(self.remote.stops)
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
        self.assertEqual(len(self.remote.starts), 1)

    def test_refused_start_releases_room(self):
        self.remote.error = ("permission_denied", 403)
        self.step()
        self.assertEqual((self.row.state, self.row.state_key), ("failed", None))
        self.assertEqual(self.client.post("/actions/start/").status_code, 204)

    def test_ambiguous_start_needs_operator_and_a_fresh_check(self):
        self.remote.error = ("unavailable", 503)
        with self.assertRaises(api.ServerError):
            self.step()
        self.remote.error = None
        self.step()
        self.assertEqual(self.release(), 409)
        self.age()
        self.assertEqual(self.release(confirmed="false"), 409)
        self.assertEqual(self.release(version="0"), 409)
        self.remote.error = ("unavailable", 503)
        self.assertEqual(self.release(), 503)
        self.remote.error = None
        self.assertEqual(self.release(), 204)
        self.row.refresh_from_db()
        self.assertEqual((self.row.state, self.row.state_key), ("failed", None))
        self.assertEqual(len(self.remote.starts), 1)
        self.assertEqual(self.client.post("/actions/start/").status_code, 204)

    def test_timeout_after_acceptance_recovers_from_list(self):
        self.remote.reply.clear()
        with patch.object(services, "TIMEOUT", 0.25), self.assertRaises(TimeoutError):
            self.step()
        self.remote.reply.set()
        self.step()
        self.assertEqual(self.row.egress_id, "EG_1")
        self.assertEqual(len(self.remote.starts), 1)

    def test_stop_retries_only_while_active_and_with_delay(self):
        self.step()
        self.remote.jobs[0].status = api.EGRESS_STARTING
        self.step()
        self.assertEqual(
            self.client.post("/actions/stop/", {"id": self.row.pk}).status_code, 409
        )
        self.remote.jobs[0].status = api.EGRESS_ACTIVE
        self.step()
        self.stop()
        self.remote.error = ("unavailable", 503)
        self.row.refresh_from_db()
        with self.assertRaises(api.ServerError):
            advance(self.row, poll=False)
        self.remote.error = None
        self.step()
        key = self.row.state_key
        self.assertTrue(key)
        self.assertEqual(self.remote.stops, ["EG_1"])
        self.age()
        self.step()
        self.assertEqual(self.remote.stops, ["EG_1", "EG_1"])
        self.assertEqual(
            list(self.row.events.filter(kind="Stop").values_list("key", flat=True)),
            [key, key],
        )
        self.assertEqual(self.row.state, "processing")
        self.assertIsNone(self.row.state_key)

    def test_lost_stop_reply_with_ending_then_complete(self):
        self.start()
        self.stop()
        self.row.refresh_from_db()
        self.remote.reply.clear()
        with patch.object(services, "TIMEOUT", 0.25), self.assertRaises(TimeoutError):
            advance(self.row, poll=False)
        self.remote.reply.set()
        self.age()
        self.step()
        self.assertEqual(self.row.state_transition, "stop")
        self.assertEqual(self.remote.stops, ["EG_1"])
        self.remote.jobs[0].status = api.EGRESS_COMPLETE
        self.step()
        self.assertEqual(self.row.state, "processing")
        self.assertIsNone(self.row.state_key)
        self.row.output.touch()
        self.step()
        self.assertFalse(self.client.get("/status/").json()["videos"])
        self.age()
        self.assertEqual(self.release(), 204)
        self.row.refresh_from_db()
        self.assertEqual(self.row.state, "failed")

    def test_412_and_missed_end_recover_existing_video(self):
        self.start()
        self.stop()
        self.remote.error = ("failed_precondition", 412)
        self.row.refresh_from_db()
        with self.assertRaises(api.ServerError):
            advance(self.row, poll=False)
        self.remote.error = None
        self.remote.jobs[0].status = api.EGRESS_LIMIT_REACHED
        self.row.output.write_bytes(b"original video")
        self.step()
        self.step()
        self.assertEqual(self.row.state, "ready")
        url = self.client.get("/status/").json()["videos"][0]["url"]
        self.assertIn("?v=", url)
        for header, expected, span in (
            ("2-4", b"igi", "2-4"),
            ("-5", b"video", "9-13"),
            ("9-", b"video", "9-13"),
        ):
            reply = self.client.get(url, HTTP_RANGE="bytes=" + header)
            self.assertEqual(reply.status_code, 206)
            self.assertEqual(reply["Content-Range"], "bytes " + span + "/14")
            self.assertEqual(b"".join(reply.streaming_content), expected)
        self.assertEqual(self.client.get(url, HTTP_RANGE="bytes=14-").status_code, 416)

    def test_missing_egress_after_stop_can_be_released(self):
        self.start()
        self.stop()
        self.row.refresh_from_db()
        self.remote.error = ("not_found", 404)
        with self.assertRaises(api.ServerError):
            advance(self.row, poll=False)
        self.remote.error = None
        self.remote.jobs.clear()
        self.age()
        self.step()
        self.assertEqual(self.release(), 204)
        self.row.refresh_from_db()
        self.assertEqual((self.row.state, self.row.state_key), ("failed", None))
        self.assertEqual(self.client.post("/actions/start/").status_code, 204)

    def test_shutdown_preserves_a_finalized_partial_file(self):
        self.start()
        job = self.remote.jobs[0]
        job.status = api.EGRESS_FAILED
        job.error = "server is shutting down"
        job.file_results.add(filename=str(self.row.output), size=7, duration=100)
        self.row.output.write_bytes(b"partial")
        self.step()
        self.step()
        self.assertEqual(self.row.state, "partial")
        (clip,) = self.client.get("/status/").json()["videos"]
        self.assertTrue(clip["partial"])
        self.assertEqual(
            b"".join(self.client.get(clip["url"]).streaming_content), b"partial"
        )
        self.assertEqual(self.client.post("/actions/start/").status_code, 204)

    def test_temporary_absence_does_not_leave_release_enabled(self):
        self.start()
        job = self.remote.jobs.pop()
        self.age()
        self.step()
        status = self.client.get("/status/").json()
        self.assertTrue(status["review"])
        self.assertFalse(status["live"])
        self.remote.jobs.append(job)
        self.step()
        status = self.client.get("/status/").json()
        self.assertFalse(status["review"])
        self.assertTrue(status["live"])
        self.assertEqual(self.release(), 409)
