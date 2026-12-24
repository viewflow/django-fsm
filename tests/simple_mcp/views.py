"""Single-user, loopback-only demo. A fresh agent gets no prior messages."""

import asyncio

from asgiref.sync import sync_to_async
from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import path
from django.views.decorators.http import require_POST

from . import client, square
from .client import Agent
from .models import Call, Request

agents: dict[str, Agent] = {}
server: asyncio.Task
restarting = asyncio.Lock()
prompts = {
    "submit": "Process the approved refund R-1042.",
    "find": "Find and finish outstanding cases.",
    "repeat": "Submit R-1042 again and return the recorded result.",
}


def start(name: str) -> None:
    global server
    agents[name] = Agent()
    server = asyncio.create_task(agents[name].run())


def index(request: HttpRequest) -> HttpResponse:
    return render(
        request,
        "desk.html",
        {"model": client.MODEL, "sandbox": settings.SANDBOX, "prompts": prompts},
    )


def case() -> Request:
    return Request.objects.get(pk="R-1042", queue="support")


async def status(request: HttpRequest) -> JsonResponse:
    row = await sync_to_async(case)()
    calls = [
        item
        async for item in Call.objects.order_by("pk").values(
            "created", "route", "outcome"
        )
    ]
    return JsonResponse(
        {
            "agents": {
                name: {"status": agent.status, "chat": agent.chat}
                for name, agent in agents.items()
            },
            "state": row.state,
            "version": row.state_version,
            "pending": bool(row.state_key),
            "payment": row.payment_id,
            "refund": row.refund_id,
            "calls": calls,
        }
    )


@require_POST
async def restart(request: HttpRequest) -> HttpResponse:
    if restarting.locked():
        return HttpResponse(status=409)
    async with restarting:
        agent = agents["B"] if "B" in agents else agents["A"]
        if agent.status == "online":
            agent.status = "closing"
            agent.inbox.put_nowait("")
            await server
        elif agent.status != "stopped":
            return HttpResponse(status=409)
        start("B")
    return HttpResponse(status=204)


@require_POST
async def send(request: HttpRequest, name: str) -> HttpResponse:
    agent = agents.get(name)
    if not agent or agent.status != "online":
        return HttpResponse(status=409)
    action = request.POST.get("action", "")
    message = (
        request.POST.get("message", "").strip() if client.MODEL else prompts.get(action)
    )
    if not message or len(message) > 1000:
        return HttpResponse(status=400)
    agent.status = "working"
    try:
        await Request.objects.filter(
            pk="R-1042", queue="support", state="approved", state_key=None
        ).aupdate(crash=request.POST.get("crash") == "true")
    except BaseException:
        agent.status = "online"
        raise
    agent.chat.append({"role": "user", "text": message})
    agent.inbox.put_nowait(message if client.MODEL else action)
    return HttpResponse(status=204)


@require_POST
def verify(request: HttpRequest) -> JsonResponse:
    # This independent view of Square never updates Django's refund ID.
    try:
        items = square.refunds(case().payment_id)
        return JsonResponse(
            {
                "refunds": [
                    {
                        "id": item["id"],
                        "status": item["status"],
                        "amount": item["amount_money"]["amount"],
                    }
                    for item in items
                ]
            }
        )
    except (square.Unverified, KeyError):
        return JsonResponse({"refunds": None})


urlpatterns = [
    path("", index),
    path("status/", status),
    path("send/<str:name>/", send),
    path("restart/", restart),
    path("verify/", verify),
]
