"""Django durable transitions keep external awaits outside both writes."""

import asyncio
from concurrent.futures import Future
from threading import Event, get_ident
from unittest import skipUnless
from unittest.mock import AsyncMock, patch

from asgiref.sync import ThreadSensitiveContext, async_to_sync, sync_to_async
from django.db import connection, models, transaction
from django.test import TransactionTestCase

from django_fsm import (
    ConcurrentTransition,
    FSMField,
    RecoveryConflict,
    RecoveryRequired,
    TransitionConditionsUnmet,
    TransitionNotAllowed,
    acan_proceed,
    ahas_transition_perm,
    transition,
)
from django_fsm.fields import _on_database_thread
from django_fsm.persistence import Execution

from . import passthrough


class AsyncPayment(models.Model):
    state = FSMField(default="pending", durable=True)
    delivery = FSMField(default="new", durable=True)
    amount = models.IntegerField(default=100)
    receipt = models.CharField(max_length=100, default="")
    blocked = models.BooleanField(default=False)

    async def eligible(self):
        return not self.blocked

    def unblocked(self):
        # Also exercises a guard reading the live target on the writer thread.
        assert self.state == "paid"
        return ~models.Exists(
            AsyncPayment.objects.filter(pk=models.OuterRef("pk"), blocked=True)
        )

    @state.transition(
        source="pending",
        target="paid",
        inputs=["amount"],
        results=["receipt"],
        conditions=[eligible],
        guards=[unblocked],
        permission=None,
    )
    @passthrough
    async def capture(self, charge):
        key = await self.capture.akey()
        assert key == await self.capture.akey()
        self.receipt = await charge(self.amount, key=key)
        return self.receipt

    @capture.commit
    def invoice(self):
        assert connection.in_atomic_block
        assert self.state == "paid"
        AsyncInvoice.objects.create(payment=self, receipt=self.receipt)
        if not self.receipt:
            raise ValueError("Missing receipt")

    @transition(field="state", source="pending", target="failed")
    def decline(self):
        pass

    @state.transition(source="pending", target="failed")
    async def reject(self):
        pass

    @state.transition(source="pending", target="paid")
    async def nested(self):
        await self.close()

    @state.transition(source="paid", target="closed")
    async def close(self):
        pass

    @state.transition(source="paid", target="archived")
    def archive(self):
        pass

    @delivery.transition(source="new", target="sent")
    async def send(self):
        pass

    @delivery.transition(
        source="new",
        target="sent",
        label="Send receipt",
        permission="testapp.change_asyncpayment",
    )
    async def notify(self, provider):
        await provider(key=await self.notify.akey())


class AsyncInvoice(models.Model):
    payment = models.OneToOneField(AsyncPayment, on_delete=models.CASCADE)
    receipt = models.CharField(max_length=100)


class DurableAsyncTests(TransactionTestCase):
    def setUp(self):
        self.p = AsyncPayment.objects.create()

    async def test_claim_precedes_provider_and_completion_includes_receipt(self):
        p = self.p

        async def provider(amount, *, key):
            self.assertEqual(amount, 100)
            self.assertTrue(key)
            self.assertTrue(await sync_to_async(transaction.get_autocommit)())
            row = await AsyncPayment.objects.aget(pk=p.pk)
            self.assertEqual(
                (
                    row.state,
                    row.state_version,
                    row.state_key,
                    row.state_transition,
                    row.receipt,
                ),
                ("pending", 1, key, "capture", ""),
            )
            self.assertFalse(await AsyncInvoice.objects.aexists())
            self.assertEqual((p.state, p.state_key), ("paid", key))
            return "receipt"

        p.receipt = "unverified"
        call = p.capture(provider)
        self.assertTrue(p.capture.is_async)
        self.assertTrue(p.capture.is_durable)
        self.assertTrue(await acan_proceed(p.capture))
        self.assertTrue(await ahas_transition_perm(p.capture, None))
        self.assertEqual(p.state_version, 0)
        self.assertEqual(await call, "receipt")
        self.assertEqual((p.state, p.state_version, p.state_key), ("paid", 2, None))
        await p.arefresh_from_db()
        self.assertEqual(
            (p.state, p.receipt, p.state_transition), ("paid", "receipt", None)
        )
        self.assertEqual(
            (await AsyncInvoice.objects.aget(payment=p)).receipt, p.receipt
        )

    async def test_string_permission_while_delivery_is_interrupted(self):
        class Operator:
            def has_perm(self, permission, obj=None):
                if permission != "testapp.change_asyncpayment" or obj is None:
                    return False
                return AsyncPayment.objects.filter(pk=obj.pk).exists()

        with self.assertRaises(TimeoutError):
            await self.p.notify(AsyncMock(side_effect=TimeoutError))
        payment = await AsyncPayment.objects.aget(pk=self.p.pk)
        user = Operator()
        self.assertFalse(await ahas_transition_perm(payment.notify, user))
        self.assertTrue(await payment.notify.ahas_perm(user))
        self.assertEqual(await payment.notify.alabel(), "Send receipt")

        partial = await AsyncPayment.objects.only("delivery").aget(pk=self.p.pk)
        self.assertEqual(await partial.notify.alabel(), partial.notify.label)
        self.assertTrue(await partial.notify.ahas_perm(user))
        deferred = await AsyncPayment.objects.defer("delivery").aget(pk=self.p.pk)
        with self.assertRaisesRegex(ValueError, "Load delivery"):
            await deferred.notify.ahas_perm(user)

        await payment.notify.areconcile(payment.delivery_key)
        self.assertFalse(await payment.notify.ahas_perm(user))
        self.assertEqual(await payment.notify.alabel(), "Notify")

    async def test_retry_renews_and_failed_hook_only_rolls_back_completion(self):
        p = self.p
        provider = AsyncMock(side_effect=[TimeoutError, "", "verified"])
        with self.assertRaises(TimeoutError):
            await p.capture(provider)
        key = p.state_key
        self.assertTrue(key)
        self.assertFalse(await acan_proceed(p.capture))
        with self.assertRaises(RecoveryRequired):
            await p.capture(provider)
        p.blocked = True
        with self.assertRaises(TransitionConditionsUnmet):
            await p.capture.aretry(key, provider)
        p.blocked = False
        with self.assertRaisesRegex(ValueError, "Missing receipt"):
            await p.capture.aretry(key, provider)
        self.assertEqual((p.state, p.state_version, p.state_key), ("pending", 2, key))
        self.assertFalse(await AsyncInvoice.objects.aexists())
        worker = await AsyncPayment.objects.aget(pk=p.pk)
        self.assertEqual(
            (worker.state_version, worker.state_key, worker.receipt), (2, key, "")
        )
        self.assertEqual(await worker.capture.aretry(key, provider), "verified")
        self.assertEqual(
            (worker.state, worker.state_version, worker.state_key), ("paid", 4, None)
        )
        self.assertEqual(await AsyncInvoice.objects.acount(), 1)
        self.assertEqual([c.kwargs["key"] for c in provider.await_args_list], [key] * 3)

    async def test_renewal_fences_late_response_and_stale_recovery(self):
        accepted = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def slow(amount, *, key):
            calls.append(key)
            accepted.set()
            await release.wait()
            return "late"

        async def lost(amount, *, key):
            calls.append(key)
            raise TimeoutError

        first = asyncio.create_task(self.p.capture(slow))
        try:
            await asyncio.wait_for(accepted.wait(), 5)
            stale = await AsyncPayment.objects.aget(pk=self.p.pk)
            worker = await AsyncPayment.objects.aget(pk=self.p.pk)
            key = worker.state_key
            self.assertTrue(key)
            with self.assertRaises(TimeoutError):
                await worker.capture.aretry(key, lost)
            self.assertEqual((worker.state_key, worker.state_version), (key, 2))
            with self.assertRaises(ConcurrentTransition):
                await stale.capture.aretry(key, lost)
            stale.receipt = "stale"
            with self.assertRaises(ConcurrentTransition):
                await stale.capture.areconcile(key)
        finally:
            release.set()
        with self.assertRaises(ConcurrentTransition):
            await first
        self.assertEqual(calls, [key, key])
        self.assertFalse(await AsyncInvoice.objects.aexists())
        await worker.arefresh_from_db()
        self.assertEqual((worker.state_key, worker.receipt), (key, ""))
        worker.receipt = "verified"
        await worker.capture.areconcile(key)
        invoice = await AsyncInvoice.objects.aget(payment=worker)
        self.assertEqual(invoice.receipt, "verified")

    async def test_reconcile_success_and_local_alternatives(self):
        for alternative in (None, "decline", "reject"):
            p = await AsyncPayment.objects.acreate()
            provider = AsyncMock(side_effect=TimeoutError)
            with self.assertRaises(TimeoutError):
                await p.capture(provider)
            key = p.state_key
            worker = await AsyncPayment.objects.aget(pk=p.pk)
            with self.assertRaises(RecoveryConflict):
                await worker.capture.areconcile("wrong")
            worker.blocked = True  # Verified completion skips admission.
            worker.receipt = "verified"
            via = getattr(worker, alternative) if alternative else None
            await worker.capture.areconcile(key, via=via)
            with self.assertRaises(RecoveryConflict):
                await worker.capture.areconcile(key)
            provider.assert_awaited_once()
            await worker.arefresh_from_db()
            self.assertEqual(worker.state, "failed" if alternative else "paid")
            self.assertEqual(worker.receipt, "" if alternative else "verified")
            self.assertEqual((worker.state_version, worker.state_key), (2, None))
            self.assertEqual(
                await AsyncInvoice.objects.filter(payment=p).aexists(), not alternative
            )

    async def test_frozen_inputs_and_guards_apply_on_both_writes(self):
        for column, value in (("amount", 101), ("blocked", True)):
            for early in (True, False):
                with self.subTest(column=column, early=early):
                    p = await AsyncPayment.objects.acreate()

                    async def change():
                        await AsyncPayment.objects.filter(pk=p.pk).aupdate(
                            **{column: value}
                        )

                    async def reply(*args, **kwargs):
                        await change()
                        return "receipt"

                    provider = AsyncMock(side_effect=reply)
                    if early:
                        await change()
                    with self.assertRaises(ConcurrentTransition):
                        await p.capture(provider)
                    self.assertEqual(provider.await_count, 0 if early else 1)
                    await p.arefresh_from_db()
                    self.assertEqual(
                        (p.state, p.receipt, bool(p.state_key)),
                        ("pending", "", not early),
                    )
                    self.assertFalse(
                        await AsyncInvoice.objects.filter(payment=p).aexists()
                    )

    async def test_task_ownership_cancellation_and_independent_field(self):
        p = self.p
        accepted = asyncio.Event()

        async def provider(*args, **kwargs):
            accepted.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(p.capture(provider))
        try:
            await asyncio.wait_for(accepted.wait(), 5)
            with self.assertRaisesRegex(RuntimeError, "Another task"):
                await p.capture(provider)
            with self.assertRaisesRegex(RuntimeError, "Another task"):
                _ = p.state
            with self.assertRaisesRegex(RuntimeError, "Another task"):
                await p.capture.akey()
            with self.assertRaisesRegex(RuntimeError, "Another thread"):
                await sync_to_async(getattr)(p, "state")
            await p.send()
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual((p.delivery, p.state, p.state_version), ("sent", "pending", 1))
        key = p.state_key
        p.receipt = "verified"
        await p.capture.areconcile(key)
        self.assertEqual(p.state, "paid")

    async def test_nesting_and_invalid_instances_fail_before_dispatch(self):
        with self.assertRaisesRegex(TransitionNotAllowed, "Cannot nest"):
            await self.p.nested()
        self.assertEqual(self.p.state_version, 0)
        charge = AsyncMock()
        with self.assertRaisesRegex(ValueError, "Save the model"):
            await AsyncPayment().capture(charge)
        deferred = await AsyncPayment.objects.defer("amount").aget(pk=self.p.pk)
        with self.assertRaisesRegex(ValueError, "amount"):
            await deferred.capture(charge)
        with patch("django.db.router.db_for_write", return_value="other"):
            with self.assertRaisesRegex(ValueError, "write database"):
                await self.p.capture(charge)
        charge.assert_not_awaited()

    async def test_router_can_inspect_state_on_database_thread(self):
        observed = []

        def route(model, instance=None, **hints):
            if isinstance(instance, AsyncPayment):
                observed.append(instance.state)
            return "default"

        with patch("django.db.router.db_for_write", side_effect=route):
            await self.p.capture(AsyncMock(return_value="receipt"))
        self.assertEqual(observed[0], "pending")
        self.assertIn("paid", observed[1:])
        self.assertEqual(self.p.state, "paid")

    async def test_on_commit_can_start_the_next_transition(self):
        for check in (False, True):
            with self.subTest(check=check):
                p = await AsyncPayment.objects.acreate()
                seen = []

                def hook(payment):
                    def archive_if_ready():
                        seen.append(
                            (payment.state, payment.state_version, payment.state_key)
                        )
                        if payment.archive.can_proceed():
                            payment.archive()

                    transaction.on_commit(
                        archive_if_ready if check else payment.archive
                    )

                with patch.object(
                    AsyncPayment.capture._descriptor, "commit_hook", hook
                ):
                    await p.capture(AsyncMock(return_value="receipt"))
                if check:
                    self.assertEqual(seen, [("paid", 2, None)])
                self.assertEqual((p.state, p.state_version), ("archived", 3))
                await p.arefresh_from_db()
                self.assertEqual((p.state, p.state_version), ("archived", 3))

    def test_outer_atomic_rejected_on_the_database_thread(self):
        charge = AsyncMock()

        async def run():
            await self.p.capture(charge)

        with (
            transaction.atomic(),
            self.assertRaisesRegex(RuntimeError, "outside a database transaction"),
        ):
            async_to_sync(run)()
        charge.assert_not_awaited()

    def test_commit_hook_must_be_sync(self):
        async def invalid(payment):
            pass

        with self.assertRaisesRegex(TypeError, "synchronous commit hook"):
            AsyncPayment.capture._descriptor.commit(invalid)

    async def test_database_thread_releases_access_before_signalling(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                execution = Execution(self.p.capture)
                finished = Future()
                seen = []
                finished.add_done_callback(
                    lambda _: seen.append(execution.storage_thread)
                )

                def operation():
                    self.assertEqual(execution.storage_thread, get_ident())
                    if fail:
                        raise ValueError("rollback")

                with patch("django_fsm.fields.Future", return_value=finished):
                    if fail:
                        with self.assertRaisesRegex(ValueError, "rollback"):
                            await _on_database_thread(execution, operation)
                    else:
                        await _on_database_thread(execution, operation)
                self.assertEqual(seen, [None])

    def test_cancellation_waits_for_commit_or_rollback(self):
        for pause, receipt, shutdown in (
            (1, "receipt", False),
            (2, "receipt", False),
            (2, "", False),
            (1, "receipt", True),
            (2, "receipt", True),
            (2, "", True),
        ):
            with self.subTest(write=pause, receipt=receipt, shutdown=shutdown):
                payment = AsyncPayment.objects.create()
                provider = AsyncMock(return_value=receipt)
                release = Event()
                entered = asyncio.Event()
                writes = 0
                db_thread = get_ident()

                def block_update(execute, sql, params, many, context):
                    nonlocal writes
                    result = execute(sql, params, many, context)
                    if sql.startswith("UPDATE"):
                        writes += 1
                        self.assertEqual(get_ident(), db_thread)
                        if writes == pause:
                            loop.call_soon_threadsafe(entered.set)
                            self.assertTrue(release.wait(10))
                    return result

                async def cancel():
                    nonlocal loop
                    loop = asyncio.get_running_loop()
                    existing = asyncio.all_tasks()
                    task = asyncio.create_task(payment.capture(provider))
                    try:
                        await asyncio.wait_for(entered.wait(), 5)
                        # asyncio.run() cancels the storage task too at shutdown.
                        targets = asyncio.all_tasks() - existing if shutdown else {task}
                        if shutdown:
                            self.assertGreaterEqual(len(targets), 2)
                        for _ in range(2):
                            for target in targets:
                                target.cancel()
                            await asyncio.sleep(0)
                        self.assertFalse(task.done())
                        self.assertEqual(payment.state_version, pause - 1)
                        with self.assertRaisesRegex(RuntimeError, "Another task"):
                            _ = payment.state
                    finally:
                        release.set()
                    with self.assertRaises(asyncio.CancelledError) as caught:
                        await task
                    if not receipt:
                        self.assertIsInstance(caught.exception.__cause__, ValueError)

                loop = None
                with connection.execute_wrapper(block_update):
                    async_to_sync(cancel)()
                row = AsyncPayment.objects.get(pk=payment.pk)
                self.assertEqual(provider.await_count, pause - 1)
                self.assertEqual(row.state_version, pause if receipt else 1)
                self.assertEqual(
                    (payment.state, payment.state_version, payment.state_key),
                    (row.state, row.state_version, row.state_key),
                )
                if pause == 1 or not receipt:
                    self.assertTrue(row.state_key)
                    self.assertEqual((row.state, row.receipt), ("pending", ""))
                    self.assertFalse(AsyncInvoice.objects.filter(payment=row).exists())
                else:
                    self.assertIsNone(row.state_key)
                    self.assertEqual((row.state, row.receipt), ("paid", "receipt"))
                    self.assertEqual(
                        AsyncInvoice.objects.get(payment=row).receipt, "receipt"
                    )

    @skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
    def test_two_connections_contend_on_the_same_snapshot(self):
        from concurrent.futures import ThreadPoolExecutor
        from queue import Queue
        from time import monotonic, sleep

        pk = self.p.pk
        sessions = Queue()
        calls = []

        def backend():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                return cursor.fetchone()[0]

        async def worker():
            # Each asyncio task gets its own database thread and connection.
            async with ThreadSensitiveContext():
                try:
                    payment = await AsyncPayment.objects.aget(pk=pk)
                    pid = await sync_to_async(backend)()
                    sessions.put(pid)

                    async def charge(amount, *, key):
                        self.assertEqual(await sync_to_async(backend)(), pid)
                        row = await AsyncPayment.objects.aget(pk=pk)
                        self.assertEqual(
                            (row.state, row.state_key, row.state_version),
                            ("pending", key, 1),
                        )
                        calls.append(key)
                        return "receipt"

                    await payment.capture(charge)
                    return "paid"
                except ConcurrentTransition:
                    return "conflict"
                finally:
                    await sync_to_async(lambda: connection.close())()

        async def race():
            return await asyncio.gather(worker(), worker())

        # Hold the row until PostgreSQL reports both conditional UPDATEs
        # waiting. They must contend at the database, even on one event loop.
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic(), connection.cursor() as cursor:
                AsyncPayment.objects.select_for_update().get(pk=pk)
                job = pool.submit(asyncio.run, race())
                pids = [sessions.get(timeout=10) for _ in range(2)]
                self.assertNotEqual(*pids)
                deadline = monotonic() + 10
                while True:
                    cursor.execute(
                        "SELECT cardinality(pg_blocking_pids(%s)), "
                        "cardinality(pg_blocking_pids(%s))",
                        pids,
                    )
                    if all(cursor.fetchone()):
                        break
                    if monotonic() >= deadline:
                        self.fail("Both async workers must reach the row lock")
                    sleep(0.01)
            self.assertCountEqual(job.result(timeout=10), ["paid", "conflict"])

        self.assertEqual(len(calls), 1)
        self.p.refresh_from_db()
        self.assertEqual(
            (self.p.state, self.p.state_version, self.p.state_key), ("paid", 2, None)
        )
        self.assertEqual(AsyncInvoice.objects.get(payment=self.p).receipt, "receipt")
