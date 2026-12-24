"""No credentials, network, model or browser. Real clients launch real MCP servers."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
import socket
from threading import Barrier
from unittest.mock import patch

import httpx
from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase
from django_fsm import ConcurrentTransition
from mcp import McpError
from mcp.shared.session import CONNECTION_CLOSED
from mcp.types import CallToolResult

from . import client, demo, square, views
from .client import connect
from .models import Call, Request
from .server import operate


class RefundTests(TransactionTestCase):
    def setUp(self):
        self.assertFalse(settings.SANDBOX)
        self.assertTrue(hasattr(settings, "TEMP_HOME"))
        self.assertEqual(
            str(connection.settings_dict["NAME"]), str(settings.DATA / "desk.sqlite3")
        )
        self.addCleanup((settings.DATA / "provider.sqlite3").unlink, missing_ok=True)
        demo.seed()
        self.row = Request.objects.get()
        self.posts = Call.objects.filter(route="POST /v2/refunds")

    def test_occupied_port_stops_before_creating_a_payment_or_agent(self):
        with (
            socket.socket() as busy,
            patch("uvicorn.Config.configure_logging"),
            self.assertLogs("uvicorn.error", "ERROR"),
            patch.object(demo, "seed") as payment,
            patch.object(views, "start") as start,
        ):
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            with self.assertRaises(SystemExit) as error:
                demo.run(busy.getsockname()[1])
            self.assertNotEqual(error.exception.code, 0)
            payment.assert_not_called()
            start.assert_not_called()

    def test_seed_reports_invalid_token_and_preserves_payment_key(self):
        self.row.delete()
        key = (settings.DATA / "seed-key").read_text()
        response = httpx.Response(
            401,
            json={"errors": [{"code": "UNAUTHORIZED", "detail": "secret"}]},
            request=httpx.Request("POST", "https://test"),
        )
        with (
            self.settings(SANDBOX=True),
            patch.dict(os.environ, SQUARE_SANDBOX_TOKEN="secret"),
            patch.object(httpx, "request", return_value=response),
            self.assertRaisesRegex(SystemExit, "401.*SQUARE_SANDBOX_TOKEN") as error,
        ):
            demo.seed()
        self.assertNotIn("secret", str(error.exception))
        self.assertEqual((settings.DATA / "seed-key").read_text(), key)
        self.assertFalse(Request.objects.exists())

    async def test_overlapping_restarts_only_launch_one_agent(self):
        a = client.Agent()
        a.status = "online"
        stopped = asyncio.Event()
        finish = asyncio.Event()

        async def close():
            await a.inbox.get()
            a.status = "stopped"
            stopped.set()
            await finish.wait()

        with (
            patch.object(views, "agents", {"A": a}),
            patch.object(views, "server", asyncio.create_task(close()), create=True),
            patch.object(views, "start") as start,
        ):
            first = asyncio.create_task(self.async_client.post("/restart/"))
            try:
                await asyncio.wait_for(stopped.wait(), 5)
                with self.assertLogs("django.request", "WARNING"):
                    second = await self.async_client.post("/restart/")
                self.assertEqual(second.status_code, 409)
            finally:
                finish.set()
                response = await first
            self.assertEqual(response.status_code, 204)
            start.assert_called_once_with("B")

    async def test_new_mcp_session_after_server_exit(self):
        await Request.objects.aupdate(crash=True)
        args = {"request_id": "R-1042"}
        async with connect() as first:
            tools = (await first.list_tools()).tools
            self.assertEqual(
                {t.name for t in tools},
                {
                    "list_pending_requests",
                    "submit_refund",
                    "recover_refund",
                    "get_refund_status",
                },
            )
            for tool in tools:
                fields = [] if tool.name.startswith("list") else ["request_id"]
                self.assertEqual(list(tool.inputSchema["properties"]), fields)
            with self.assertRaises(McpError) as lost:
                await first.call_tool("submit_refund", args)
            self.assertEqual(lost.exception.error.code, CONNECTION_CLOSED)

        row = await Request.objects.aget()
        self.assertEqual(
            (
                row.state,
                row.state_version,
                row.state_transition,
                row.refund_id,
                row.crash,
            ),
            ("approved", 1, "submit", None, False),
        )
        self.assertTrue(row.state_key)
        # The desk can see the provider's effect but has no refund ID in Django.
        snapshot = (await self.async_client.post("/verify/")).json()
        (original,) = snapshot["refunds"]
        self.assertEqual(original["amount"], 2000)
        self.assertIsNone((await Request.objects.aget()).refund_id)
        async with connect() as second:
            result = await second.call_tool("list_pending_requests")
            (case,) = result.structuredContent["requests"]
            self.assertEqual(case["state"], "unverified")
            self.assertNotIn(row.state_key, str(result))
            request = {"request_id": case["request_id"]}
            for name in ("recover_refund", "submit_refund", "get_refund_status"):
                answer = (await second.call_tool(name, request)).structuredContent
                self.assertEqual(
                    (answer["state"], answer["refund_id"]),
                    ("completed", original["id"]),
                )
        row = await Request.objects.aget()
        self.assertEqual(
            (row.state_version, row.state_key, row.refund_id), (3, None, original["id"])
        )
        self.assertEqual(await self.posts.acount(), 1)

    async def test_handoff_starts_a_clean_model_conversation(self):
        def tool(name, args):
            return {
                "tool_calls": [
                    {
                        "id": "same-id",
                        "type": "function",
                        "function": {"name": name, "arguments": args},
                    }
                ]
            }

        args = '{"request_id":"R-1042"}'
        replies = [
            tool("submit_refund", args),
            tool("list_pending_requests", ""),
            tool("recover_refund", args),
            {"content": "Done"},
        ]
        conversations = []

        async def model(messages, tools):
            conversations.append(messages.copy())
            return replies.pop(0)

        async def wait_for_agent(name, status):
            async with asyncio.timeout(12):
                while views.agents[name].status != status:
                    await asyncio.sleep(0.01)

        with (
            patch.object(client, "MODEL", "test"),
            patch.object(client, "completion", model),
            patch.object(views, "agents", {}),
        ):
            views.start("A")
            try:
                await wait_for_agent("A", "online")
                await self.async_client.post(
                    "/send/A/", {"message": "Only A knows R-1042", "crash": "true"}
                )
                await wait_for_agent("A", "stopped")
                await self.async_client.post("/restart/")
                await wait_for_agent("B", "online")
                self.assertEqual(views.agents["B"].chat, [])
                key = (await Request.objects.aget()).state_key
                self.assertTrue(key)
                await self.async_client.post(
                    "/send/B/", {"message": "Find outstanding cases."}
                )
                await wait_for_agent("B", "online")
                self.assertEqual(
                    conversations[1],
                    [
                        {"role": "system", "content": client.INSTRUCTIONS},
                        {"role": "user", "content": "Find outstanding cases."},
                    ],
                )
                self.assertNotIn(key, str(conversations))
                # The model must also receive valid JSON on the following turn.
                function = conversations[2][-2]["tool_calls"][0]["function"]
                self.assertEqual(function["arguments"], "{}")
                self.assertEqual((await Request.objects.aget()).state, "completed")
                self.assertEqual(await self.posts.acount(), 1)
            finally:
                for agent in views.agents.values():
                    agent.inbox.put_nowait("")
                await views.server

    def test_model_errors_give_local_setup_hints(self):
        for status, hint in ((400, "tool support"), (404, "pull the model")):
            request = httpx.Request("POST", "https://test")
            response = httpx.Response(status, text="secret", request=request)
            error = httpx.HTTPStatusError("secret", request=request, response=response)
            message = client.agent_error(error)
            self.assertIn(hint, message)
            self.assertNotIn("secret", message)
        self.assertIn("timed out", client.agent_error(httpx.ReadTimeout("secret")))

    async def test_access_error_stops_a_batch_before_the_next_submission(self):
        calls = [
            {
                "id": case,
                "function": {
                    "name": "submit_refund",
                    "arguments": json.dumps({"request_id": case}),
                },
            }
            for case in ("R-1042", "R-1043")
        ]
        denied = CallToolResult(
            content=[],
            structuredContent={
                "state": "approved",
                "error": "square_access_denied",
            },
        )
        agent = client.Agent()
        agent.inbox.put_nowait("Submit both cases")
        agent.inbox.put_nowait("")
        with (
            patch.object(client, "MODEL", "test"),
            patch.object(client, "completion", return_value={"tool_calls": calls}),
            patch.object(
                client.ClientSession, "call_tool", return_value=denied
            ) as tool,
        ):
            await agent.run()
        tool.assert_awaited_once_with("submit_refund", {"request_id": "R-1042"})
        self.assertIn("Square denied access", agent.chat[-1]["text"])
        self.assertEqual(len(agent.history), 1)

    async def test_model_rejection_reports_the_parameter_without_echoing_secrets(self):
        error = {
            "code": "unsupported_value",
            "param": "temperature",
            "message": "Unsupported value. Token secret-value",
        }
        response = httpx.Response(
            400, json={"error": error}, request=httpx.Request("POST", "https://test")
        )
        agent = client.Agent()
        agent.inbox.put_nowait("List cases")
        agent.inbox.put_nowait("")
        with (
            patch.object(client, "MODEL", "test"),
            patch.object(httpx.AsyncClient, "post", return_value=response) as post,
        ):
            await agent.run()
        self.assertNotIn("temperature", post.call_args.kwargs["json"])
        message = agent.chat[-1]["text"]
        self.assertIn("400", message)
        self.assertIn("unsupported_value", message)
        self.assertIn("temperature", message)
        self.assertNotIn("secret-value", message)
        self.assertEqual(len(agent.history), 1)

    async def test_sandbox_child_gets_network_settings_without_the_model_key(self):
        network = {
            "HTTPS_PROXY": "http://proxy.invalid",
            "no_proxy": "localhost",
            "SSL_CERT_FILE": "/test/ca.pem",
            "SSL_CERT_DIR": "/test/certs",
        }
        with (
            self.settings(SANDBOX=True),
            patch.dict(
                os.environ,
                network,
                SIMPLE_MCP_API_KEY="model",
                SQUARE_SANDBOX_TOKEN="test",
            ),
            patch.object(client, "stdio_client", wraps=client.stdio_client) as launch,
        ):
            async with connect():
                env = launch.call_args.args[0].env
                self.assertEqual({k: env.get(k) for k in network}, network)
                self.assertNotIn("SIMPLE_MCP_API_KEY", env)

    async def test_lost_local_result_and_duplicate_mcp_calls(self):
        args = {"request_id": self.row.pk}
        async with connect() as a, connect() as b:
            # Both processes submit the same approval with independent MCP request IDs.
            await asyncio.gather(
                a.call_tool("submit_refund", args), b.call_tool("submit_refund", args)
            )
            # Neither client needs the original responses.
            saved = await Request.objects.aget()
            self.assertEqual(saved.state, "completed")
            for session in (a, b):
                reply = await session.call_tool("submit_refund", args)
                self.assertEqual(reply.structuredContent["refund_id"], saved.refund_id)
        self.assertEqual(await self.posts.acount(), 1)

    def test_two_stale_copies_can_only_send_once(self):
        barrier = Barrier(2)

        def submit():
            try:
                row = Request.objects.get()
                barrier.wait(timeout=10)
                try:
                    return row.submit()
                except ConcurrentTransition:
                    return "stale"
            finally:
                connection.close()

        with ThreadPoolExecutor(2) as pool:
            replies = [pool.submit(submit) for _ in range(2)]
            self.assertCountEqual(
                [result.result() for result in replies], ["COMPLETED", "stale"]
            )
        self.assertEqual(self.posts.count(), 1)
        self.assertEqual(len(square.refunds(self.row.payment_id)), 1)

    async def test_scope_and_independent_approvals_on_same_payment(self):
        await Request.objects.acreate(
            pk="hidden", queue="other", amount=2000, payment_id=self.row.payment_id
        )
        for action in ("submit", "recover", "status"):
            self.assertEqual(
                await operate(action, "hidden"), {"error": "Case unavailable"}
            )
        self.assertNotIn("hidden", str(await operate("list")))
        await Request.objects.acreate(
            pk="R-1043", amount=2000, payment_id=self.row.payment_id
        )
        a = await operate("submit", self.row.pk)
        b = await operate("submit", "R-1043")
        self.assertNotEqual(a["refund_id"], b["refund_id"])
        self.assertEqual(await self.posts.acount(), 2)
        self.assertEqual((await operate("list"))["requests"], [])

    def interrupt(self):
        with patch.object(square, "submit", side_effect=square.Unverified):
            with self.assertRaises(square.Unverified):
                self.row.submit()
        self.row.refresh_from_db()
        return self.row.state_key

    def test_no_match_wrong_data_and_ambiguous_result_keep_the_key(self):
        key = self.interrupt()

        def check():
            with self.assertRaises(square.Unverified):
                self.row.recover()
            self.row.refresh_from_db()
            self.assertEqual((self.row.state_key, self.row.refund_id), (key, None))

        check()
        row = self.row
        valid = {**row.payload, "id": "rf_1", "status": "COMPLETED"}
        for change in (
            {"payment_id": "other"},
            {"reason": "unrelated"},
            {"amount_money": {"amount": 2000, "currency": "EUR"}},
            {"amount_money": {"amount": 1999, "currency": "USD"}},
            {"status": "unknown"},
        ):
            with patch.object(square, "refunds", return_value=[{**valid, **change}]):
                check()
        with patch.object(
            square, "refunds", return_value=[valid, {**valid, "id": "rf_2"}]
        ):
            check()
        self.assertFalse(self.posts.exists())

    def test_recovery_matches_the_right_partial_refund(self):
        key = self.interrupt()
        other = Request.objects.create(
            pk="R-1043", amount=2000, payment_id=self.row.payment_id
        )
        other.submit()
        with self.assertRaises(square.Unverified):
            self.row.recover()
        accepted = square.submit(key, self.row.payload)
        self.row.recover()
        self.assertEqual(self.row.refund_id, accepted["id"])
        self.assertNotEqual(other.refund_id, self.row.refund_id)
        self.assertEqual(self.posts.count(), 2)

    async def test_unknown_outcome_never_allocates_a_fresh_key(self):
        with patch.object(square, "submit", side_effect=square.Unverified):
            self.assertEqual(
                (await operate("submit", self.row.pk))["state"], "unverified"
            )
        key = (await Request.objects.aget()).state_key
        self.assertTrue(key)
        for action in ("submit", "recover", "submit"):
            self.assertEqual(
                (await operate(action, self.row.pk))["state"], "unverified"
            )
            self.assertEqual((await Request.objects.aget()).state_key, key)
        self.assertFalse(await self.posts.aexists())

    def test_pending_is_not_complete_and_refresh_never_submits(self):
        pending = {**self.row.payload, "id": "rf_known", "status": "PENDING"}
        with patch.object(square, "call", return_value=pending):
            self.row.settle(self.row.submit())
            self.row.recover()
        self.assertEqual(
            (self.row.state, self.row.refund_id, self.row.state_key),
            ("submitted", "rf_known", None),
        )
        with patch.object(
            square,
            "call",
            return_value={**pending, "id": "rf_other", "status": "COMPLETED"},
        ):
            with self.assertRaises(square.Unverified):
                self.row.recover()
        with patch.object(
            square, "call", return_value={**pending, "status": "REJECTED"}
        ) as call:
            self.row.recover()
            call.assert_called_once_with("refunds/rf_known")
        self.assertEqual(self.row.state, "failed")

    def test_changed_approval_is_fenced_before_post(self):
        Request.objects.update(amount=2500)
        with self.assertRaises(ConcurrentTransition):
            self.row.submit()
        self.assertFalse(self.posts.exists())

    async def test_denied_submission_keeps_approval_for_corrected_credentials(self):
        for number, (status, code) in enumerate(
            (
                (401, "ACCESS_TOKEN_EXPIRED"),
                (403, "INSUFFICIENT_SCOPES"),
                (400, "INSUFFICIENT_PERMISSIONS_FOR_REFUND"),
            )
        ):
            case = await Request.objects.acreate(
                pk=f"access-{number}", payment_id=self.row.payment_id, amount=2000
            )
            request = httpx.Request("POST", "https://test")
            denied = httpx.Response(
                status, json={"errors": [{"code": code}]}, request=request
            )
            refund = {**case.payload, "id": f"rf_{number}", "status": "COMPLETED"}
            accepted = httpx.Response(200, json={"refund": refund}, request=request)
            with (
                self.settings(SANDBOX=True),
                patch.dict(os.environ, SQUARE_SANDBOX_TOKEN="expired"),
                patch.object(httpx, "request", side_effect=[denied, accepted]) as http,
            ):
                result = await operate("submit", case.pk)
                self.assertEqual(result["error"], "square_access_denied")
                self.assertIn(
                    await operate("status", case.pk),
                    (await operate("list"))["requests"],
                )
                await case.arefresh_from_db()
                self.assertEqual(
                    (case.state, case.state_version, case.state_key, case.refund_id),
                    ("approved", 2, None, None),
                )
                http.assert_called_once()
                os.environ["SQUARE_SANDBOX_TOKEN"] = "corrected"
                result = await operate("submit", case.pk)
                self.assertEqual(result["state"], "completed")
                self.assertEqual(result["refund_id"], refund["id"])
                self.assertEqual(await operate("submit", case.pk), result)
                first, second = http.call_args_list
                self.assertEqual(
                    second.kwargs["headers"]["Authorization"], "Bearer corrected"
                )
                self.assertNotEqual(
                    first.kwargs["json"]["idempotency_key"],
                    second.kwargs["json"]["idempotency_key"],
                )

    async def test_refused_submit_closes_its_claim_without_a_refund(self):
        response = httpx.Response(
            400,
            json={"errors": [{"code": "REFUND_DECLINED"}]},
            request=httpx.Request("POST", "https://test"),
        )
        with (
            self.settings(SANDBOX=True),
            patch.dict(os.environ, SQUARE_SANDBOX_TOKEN="test"),
            patch.object(httpx, "request", return_value=response) as http,
        ):
            for action in ("submit", "recover", "submit"):
                result = await operate(action, self.row.pk)
                self.assertEqual(result["state"], "failed")
            http.assert_called_once()
        await self.row.arefresh_from_db()
        self.assertEqual(
            (self.row.state_version, self.row.state_key, self.row.refund_id),
            (2, None, None),
        )

    async def test_uncertain_post_and_refused_lookup_keep_the_original_claim(self):
        def error(status, *codes):
            return httpx.Response(
                status,
                json={"errors": [{"code": code} for code in codes]},
                request=httpx.Request("POST", "https://test"),
            )

        denied = httpx.Response(
            403,
            json={"errors": [{"code": "FORBIDDEN"}]},
            request=httpx.Request("GET", "https://test"),
        )
        for number, response in enumerate(
            (
                httpx.ReadTimeout("Lost response"),
                error(409, "CONFLICT"),
                error(400, "IDEMPOTENCY_KEY_REUSED"),
                error(400, "REFUND_DECLINED", "UNKNOWN"),
                error(401, "UNAUTHORIZED", "UNKNOWN"),
                error(400, "INSUFFICIENT_PERMISSIONS_FOR_REFUND", "REFUND_DECLINED"),
                error(401),
                error(503, "UNAVAILABLE"),
            )
        ):
            case = await Request.objects.acreate(
                pk=f"unknown-{number}", payment_id=self.row.payment_id, amount=2000
            )
            with (
                self.settings(SANDBOX=True),
                patch.dict(os.environ, SQUARE_SANDBOX_TOKEN="test"),
                patch.object(httpx, "request", side_effect=[response, denied]) as http,
            ):
                for action in ("submit", "recover", "submit"):
                    result = await operate(action, case.pk)
                    self.assertEqual(result["state"], "unverified")
                    if action == "recover":
                        self.assertEqual(result["error"], "square_access_denied")
                self.assertEqual(
                    [call.args[0] for call in http.call_args_list], ["POST", "GET"]
                )
                key = http.call_args_list[0].kwargs["json"]["idempotency_key"]
            await case.arefresh_from_db()
            self.assertEqual((case.state_version, case.state_key), (1, key))

    def test_sandbox_request_and_audit_redaction(self):
        body = {**self.row.payload, "id": "rf_sandbox", "status": "COMPLETED"}
        with (
            self.settings(SANDBOX=True),
            patch.dict(os.environ, SQUARE_SANDBOX_TOKEN="secret"),
            patch.object(
                httpx,
                "request",
                return_value=httpx.Response(
                    200,
                    json={"refund": body},
                    request=httpx.Request("POST", "https://test"),
                ),
            ) as http,
        ):
            self.row.submit()
        args, kwargs = http.call_args
        self.assertEqual(
            args, ("POST", "https://connect.squareupsandbox.com/v2/refunds")
        )
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer secret")
        self.assertFalse(kwargs["follow_redirects"])
        key = kwargs["json"].pop("idempotency_key")
        self.assertEqual(len(key), 32)
        self.assertEqual(kwargs["json"], self.row.payload)
        audit = str(list(Call.objects.values()))
        for value in (key, "secret", self.row.payload["reason"], "rf_sandbox"):
            self.assertNotIn(value, audit)
