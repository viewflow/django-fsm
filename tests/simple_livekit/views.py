import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from threading import Lock

from django.db import IntegrityError
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    JsonResponse,
    StreamingHttpResponse,
)
from django.shortcuts import get_object_or_404, render
from django.urls import path
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_POST
from django_fsm import ConcurrentTransition, RecoveryConflict

from . import services, worker
from .models import PLAYABLE, Event, Recording

process: subprocess.Popen | None = None
lock = Lock()


def running() -> bool:
    return process is not None and process.poll() is None


def restart() -> None:
    global process
    with lock:
        if not running():
            process = subprocess.Popen(
                [sys.executable, "-m", "tests.simple_livekit.demo", "worker"]
            )


@ensure_csrf_cookie
def index(request: HttpRequest) -> HttpResponse:
    return render(request, "studio.html")


def status(request: HttpRequest) -> JsonResponse:
    row = Recording.objects.last()
    data: dict[str, object] = {
        "worker": running(),
        "id": None,
        "state": "new",
        "events": [],
    }
    if row:
        data.update(
            id=row.pk,
            state=row.state,
            version=row.state_version,
            pending=row.state_transition,
            egress=row.egress_id,
            created=row.created.isoformat(),
            stopping=row.stop_requested and row.state == "recording",
            live=row.state == "recording" and row.is_live(),
            review=row.can_abandon(),
            events=list(
                row.events.order_by("pk").values(
                    "created", "kind", "detail", "egress_id"
                )
            ),
        )
    data["videos"] = [
        {
            "id": video.pk,
            "partial": video.state == "partial",
            "url": f"/video/{video.pk}/?v={video.created.timestamp()}",
        }
        for video in Recording.objects.filter(state__in=PLAYABLE).order_by("-pk")[:8]
        if video.has_video()
    ]
    return JsonResponse(data)


@require_POST
def command(request: HttpRequest, action: str) -> HttpResponse:
    if action == "join":
        return JsonResponse({"token": services.camera_token()})
    if action == "restart":
        restart()
    elif action == "start":
        try:
            Recording.objects.create(crash=request.POST.get("crash") == "true")
        except IntegrityError:
            return HttpResponse("The room already has an active recording.", status=409)
    elif action in ("stop", "abandon"):
        row = Recording.objects.last()
        if not row or request.POST.get("id") != str(row.pk):
            return HttpResponse("This recording is no longer current.", status=409)
        if action == "stop":
            if not row.is_live() or not Recording.objects.filter(
                pk=row.pk, state="recording"
            ).update(stop_requested=True):
                return HttpResponse("This recording is not active.", status=409)
        else:
            if (
                request.POST.get("confirmed") != "true"
                or request.POST.get("version") != str(row.state_version)
                or request.POST.get("created") != row.created.isoformat()
            ):
                return HttpResponse(
                    "Check the current recording before releasing the room.", status=409
                )
            try:
                if not worker.abandon(row):
                    return HttpResponse(
                        "LiveKit is still working or the recording has changed.",
                        status=409,
                    )
            except (ConcurrentTransition, RecoveryConflict):
                return HttpResponse(
                    "The recording has changed. Check its status.", status=409
                )
            except worker.RPC_ERRORS:
                return HttpResponse(
                    "Could not verify LiveKit status. Try again later.", status=503
                )
    else:
        raise Http404
    return HttpResponse(status=204)


@csrf_exempt
@require_POST
def webhook(request: HttpRequest, pk: int, key: str) -> HttpResponse:
    try:
        data = services.verified_event(
            request.body.decode(), request.headers.get("Authorization", ""), pk, key
        )
    except Exception:  # The SDK also raises plain Exception for a bad digest.
        return HttpResponse(status=401)
    if data and Event.objects.filter(recording_id=pk, key=key, kind="Start").exists():
        uid, info = data
        Event.objects.get_or_create(
            uid=uid, defaults=dict(recording_id=pk, key=key, **info._asdict())
        )
    return HttpResponse(status=204)


def chunks(file: Path, start: int, length: int) -> Iterator[bytes]:
    with file.open("rb") as stream:
        stream.seek(start)
        while length and (block := stream.read(min(length, 65536))):
            yield block
            length -= len(block)


def video(request: HttpRequest, pk: int) -> StreamingHttpResponse | HttpResponse:
    row = get_object_or_404(Recording, pk=pk, state__in=PLAYABLE)
    if not row.has_video():
        raise Http404
    size = row.output.stat().st_size
    start, end = 0, size - 1
    # Browsers seek with single byte ranges. Ignore multipart requests.
    match = re.fullmatch(
        r"bytes=([0-9]{0,19})-([0-9]{0,19})", request.headers.get("Range", "")
    )
    if match:
        left, right = match.groups()
        start = int(left) if left else max(0, size - int(right or 0))
        if left and right:
            end = min(end, int(right))
        if start > end:
            return HttpResponse(
                status=416, headers={"Content-Range": f"bytes */{size}"}
            )
    response = StreamingHttpResponse(
        chunks(row.output, start, end - start + 1),
        status=206 if match else 200,
        content_type="video/mp4",
    )
    response["Accept-Ranges"] = "bytes"
    response["Content-Length"] = str(end - start + 1)
    if match:
        response["Content-Range"] = f"bytes {start}-{end}/{size}"
    if "download" in request.GET:
        response["Content-Disposition"] = f'attachment; filename="studio-{pk}.mp4"'
    return response


urlpatterns = [
    path("", index),
    path("status/", status),
    path("actions/<str:action>/", command),
    path("events/<int:pk>/<slug:key>/", webhook),
    path("video/<int:pk>/", video),
]
