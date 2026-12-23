import subprocess
import sys
from threading import Lock

from django.db import IntegrityError
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import path
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_POST

from . import services
from .models import Event, Recording

worker = None
lock = Lock()


def running():
    return worker is not None and worker.poll() is None


def restart():
    global worker
    with lock:
        if not running():
            worker = subprocess.Popen(
                [sys.executable, "-m", "tests.simple_livekit.demo", "worker"]
            )


@ensure_csrf_cookie
def index(request):
    return render(request, "studio.html")


def status(request):
    row = Recording.objects.last()
    data = {"worker": running(), "id": None, "state": "new", "events": []}
    if row:
        data.update(
            id=row.pk,
            state=row.state,
            version=row.state_version,
            pending=row.state_transition,
            egress=row.egress_id,
            created=row.created,
            stopping=row.stop_requested and row.state == "recording",
            events=list(
                row.events.order_by("pk").values(
                    "created", "kind", "detail", "egress_id"
                )
            ),
        )
    data["videos"] = [
        video.pk
        for video in Recording.objects.filter(state="ready").order_by("-pk")[:8]
        if video.has_video()
    ]
    return JsonResponse(data)


@require_POST
def command(request, action):
    if action == "join":
        return JsonResponse({"token": services.camera_token()})
    if action == "restart":
        restart()
    elif action == "start":
        try:
            Recording.objects.create(crash=request.POST.get("crash") == "true")
        except IntegrityError:
            return HttpResponse("The room already has an active recording.", status=409)
    elif action == "stop":
        pk = request.POST.get("id", "")
        if not pk.isdecimal() or not Recording.objects.filter(
            pk=pk, state="recording"
        ).update(stop_requested=True):
            return HttpResponse(status=409)
    else:
        raise Http404
    return HttpResponse(status=204)


@csrf_exempt
@require_POST
def webhook(request, pk, key):
    try:
        data = services.verified_event(
            request.body.decode(), request.headers.get("Authorization", ""), pk, key
        )
    except Exception:  # The SDK also raises plain Exception for a bad digest.
        return HttpResponse(status=401)
    if data and Event.objects.filter(recording_id=pk, key=key, kind="Start").exists():
        Event.objects.get_or_create(
            uid=data.pop("uid"), defaults=dict(recording_id=pk, key=key, **data)
        )
    return HttpResponse(status=204)


def video(request, pk):
    row = get_object_or_404(Recording, pk=pk, state="ready")
    if not row.has_video():
        raise Http404
    return FileResponse(
        row.output.open("rb"),
        content_type="video/mp4",
        filename=f"studio-{pk}.mp4",
        as_attachment="download" in request.GET,
    )


urlpatterns = [
    path("", index),
    path("status/", status),
    path("actions/<str:action>/", command),
    path("events/<int:pk>/<slug:key>/", webhook),
    path("video/<int:pk>/", video),
]
