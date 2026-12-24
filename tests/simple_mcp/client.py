"""A client owns one stdio process and one conversation. The desk survives a server exit."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
import json
import os
import re
import sys

from django.conf import settings
import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .square import AccessDenied

MODEL = os.environ.get("SIMPLE_MCP_MODEL", "")
INSTRUCTIONS = """You are a support agent. Use the available tools for every request.
Find outstanding cases with list_pending_requests. Use submit_refund for approved
cases, recover_refund for unverified or submitted ones. If asked to repeat a
known request, call submit_refund with its ID. Never invent IDs. Do not retry
within a turn. Only completed means success. If a case is still unverified
after recover_refund, report that manual review is needed. Reply briefly in
the user's language."""


@asynccontextmanager
async def connect() -> AsyncIterator[ClientSession]:
    env = {"SIMPLE_MCP_DIR": str(settings.HOME)}
    if settings.SANDBOX:
        # Match the desk's HTTPX settings without inheriting model credentials.
        network = {
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
        }
        env.update((k, v) for k, v in os.environ.items() if k.upper() in network)
        env.update(
            SIMPLE_MCP_SANDBOX="1",
            SQUARE_SANDBOX_TOKEN=os.environ["SQUARE_SANDBOX_TOKEN"],
        )
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "tests.simple_mcp.server"], env=env
    )
    async with (
        stdio_client(params) as streams,
        ClientSession(
            streams[0], streams[1], read_timeout_seconds=timedelta(seconds=50)
        ) as session,
    ):
        await session.initialize()
        yield session


async def completion(messages: list[dict], tools: list[dict]) -> dict:
    url = os.environ.get("SIMPLE_MCP_BASE_URL", "http://localhost:11434/v1")
    key = os.environ.get("SIMPLE_MCP_API_KEY")
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(
            url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {key}"} if key else {},
            json={
                "model": MODEL,
                "messages": messages,
                "tools": tools,
            },
        )
        response.raise_for_status()
        return response.json()["choices"][0]["message"]


def agent_error(exc: Exception) -> str:
    if isinstance(exc, AccessDenied):
        return (
            "Square denied access. Check the Sandbox token and permissions, "
            "then restart the demo from the terminal before trying again."
        )
    if isinstance(exc, httpx.TimeoutException):
        return "The model timed out. Check the case before trying again."
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        message = f"Model endpoint returned HTTP {response.status_code}."
        if response.status_code == 404:
            message += (
                " Check the endpoint and model name. For Ollama, pull the model first."
            )
        elif response.status_code == 400:
            message += " Check the request parameters and the model's tool support."
        # Free-form messages can echo prompts or credentials.
        try:
            data = response.json()
        except ValueError:
            return message
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict):
            for field in ("code", "param"):
                value = error.get(field)
                if isinstance(value, str) and re.fullmatch(
                    r"[a-z][a-z0-9_]{0,63}", value
                ):
                    message += f" {field}={value}"
        return message
    if isinstance(exc, httpx.HTTPError):
        return "Could not reach the model endpoint. Check the connection."
    return "Check the model and its tool support."


class Agent:
    def __init__(self) -> None:
        self.chat: list[dict] = []
        self.history: list[dict] = [{"role": "system", "content": INSTRUCTIONS}]
        self.inbox: asyncio.Queue[str] = asyncio.Queue()
        self.status = "starting"

    async def run(self) -> None:
        try:
            async with connect() as session:
                tools = [
                    {
                        "type": "function",
                        "function": {
                            "name": tool.name,
                            "description": tool.description,
                            "parameters": tool.inputSchema,
                        },
                    }
                    for tool in (await session.list_tools()).tools
                ]
                while True:
                    self.status = "online"
                    message = await self.inbox.get()
                    if not message:
                        return
                    previous = len(self.history)
                    try:
                        if MODEL:
                            await self.turn(session, message, tools)
                        else:
                            await self.guided(session, message)
                    except (
                        AccessDenied,
                        httpx.HTTPError,
                        ValueError,
                        KeyError,
                        TypeError,
                        IndexError,
                    ) as exc:
                        # Drop any incomplete tool exchange.
                        del self.history[previous:]
                        self.chat.append({"role": "error", "text": agent_error(exc)})
        except Exception:
            self.chat.append(
                {
                    "role": "error",
                    "text": "MCP connection lost. Check the case before continuing.",
                }
            )
        finally:
            self.status = "stopped"

    async def call(self, session: ClientSession, name: str, args: dict) -> dict:
        self.chat.append({"role": "tool", "text": name})
        result = await session.call_tool(name, args)
        if result.isError or result.structuredContent is None:
            return {"error": "Tool call failed. Check the case."}
        if result.structuredContent.get("error") == "square_access_denied":
            # Stop the whole turn, including queued calls for other approvals.
            raise AccessDenied
        return result.structuredContent

    async def turn(
        self, session: ClientSession, message: str, tools: list[dict]
    ) -> None:
        self.history.append({"role": "user", "content": message})
        for _ in range(6):
            reply = await completion(self.history, tools)
            calls = reply.get("tool_calls")
            if not calls:
                answer = reply.get("content") or "No answer from the model."
                self.history.append({"role": "assistant", "content": answer})
                self.chat.append({"role": "assistant", "text": answer})
                return
            if len(calls) > 8:
                raise ValueError("Too many tool calls")
            self.history.append(
                {
                    "role": "assistant",
                    "content": reply.get("content"),
                    "tool_calls": calls,
                }
            )
            for call in calls:
                fn = call["function"]
                # Normalize the history too, since the next model call replays it.
                if fn["name"] == "list_pending_requests" and not fn.get("arguments"):
                    fn["arguments"] = "{}"
                result = await self.call(
                    session, fn["name"], json.loads(fn["arguments"])
                )
                self.history.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": json.dumps(result),
                    }
                )
        self.chat.append(
            {"role": "error", "text": "Tool limit reached. Check the case."}
        )

    async def guided(self, session: ClientSession, action: str) -> None:
        # The preset prompts use the same MCP tools without a model.
        if action == "find":
            cases = (await self.call(session, "list_pending_requests", {}))["requests"]
            for case in cases:
                name = (
                    "submit_refund" if case["state"] == "approved" else "recover_refund"
                )
                await self.report(session, name, case["request_id"])
            if not cases:
                self.chat.append({"role": "assistant", "text": "No outstanding cases."})
        else:
            await self.report(session, "submit_refund", "R-1042")

    async def report(self, session: ClientSession, name: str, request_id: str) -> None:
        result = await self.call(session, name, {"request_id": request_id})
        state = result.get("state", "unavailable")
        text = f"{request_id} is {state}."
        if state == "unverified":
            text += " Review the provider before taking any further action."
        if result.get("refund_id"):
            text += " Refund " + result["refund_id"]
        self.chat.append({"role": "assistant", "text": text})
