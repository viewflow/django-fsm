import asyncio
from contextlib import closing
import unittest
from enum import Enum
from functools import partial, wraps
from unittest.mock import Mock
import django_fsm as fsm


class ReviewState(Enum):
    DRAFT = "draft"
    PUBLISHED = "published"
    ARCHIVED = "archived"


class Review:
    state = fsm.State(ReviewState, default=ReviewState.DRAFT)

    @state.transition(source=ReviewState.DRAFT, target=ReviewState.PUBLISHED)
    def publish(self):
        pass

    @state.transition(source=ReviewState.PUBLISHED, target=ReviewState.ARCHIVED)
    def archive(self):
        pass

    @state.transition(
        source=ReviewState.DRAFT,
        target=ReviewState.ARCHIVED,
        conditions=[lambda instance: False],
    )
    def reject(self):
        pass


class StandaloneFSMTest(unittest.TestCase):
    def test_transition_with_partial(self):
        def record(events, instance):
            events.append(instance)

        events = []

        class Flow:
            state = fsm.State(ReviewState, default=ReviewState.DRAFT)
            publish = state.transition(
                source=ReviewState.DRAFT, target=ReviewState.PUBLISHED
            )(partial(record, events))

        flow = Flow()
        flow.publish()
        self.assertEqual(events, [flow])
        self.assertEqual(flow.state, ReviewState.PUBLISHED)

    def test_state_flow(self):
        review = Review()
        self.assertEqual(review.state, ReviewState.DRAFT)

        self.assertTrue(fsm.can_proceed(review.publish))
        self.assertFalse(fsm.can_proceed(review.reject))

        review.publish()
        self.assertEqual(review.state, ReviewState.PUBLISHED)

        # Cannot publish again
        self.assertFalse(fsm.can_proceed(review.publish))
        with self.assertRaises(fsm.TransitionNotAllowed):
            review.publish()

        # Direct assignment is blocked
        with self.assertRaises(AttributeError):
            review.state = ReviewState.ARCHIVED

        review.archive()
        self.assertEqual(review.state, ReviewState.ARCHIVED)

    def test_publish_can_be_retried_after_save_failure(self):
        class Article:
            state = fsm.State(ReviewState, default=ReviewState.DRAFT)

            @state.transition(source=ReviewState.DRAFT, target=ReviewState.PUBLISHED)
            def publish(self):
                return "published"

            @state.transition(
                source=ReviewState.DRAFT,
                target=fsm.State.RETURN_VALUE(
                    ReviewState.PUBLISHED, ReviewState.ARCHIVED
                ),
            )
            def decide(self):
                return ReviewState.ARCHIVED

            @state.on_success()
            def save(self, transition, source, target):
                self.persist(source, target, self.state)

        for name, target, result in (
            ("publish", ReviewState.PUBLISHED, "published"),
            ("decide", ReviewState.ARCHIVED, ReviewState.ARCHIVED),
        ):
            with self.subTest(name=name):
                article = Article()
                conflict = RuntimeError("stale article")
                article.persist = Mock(side_effect=[conflict, None])
                submit = getattr(article, name)
                with self.assertRaises(RuntimeError) as failure:
                    submit()
                self.assertIs(failure.exception, conflict)
                article.persist.assert_called_once_with(
                    ReviewState.DRAFT, target, target
                )
                self.assertEqual(article.state, ReviewState.DRAFT)
                self.assertEqual(submit(), result)
                self.assertEqual(article.state, target)
                self.assertEqual(article.persist.call_count, 2)
                with self.assertRaises(fsm.TransitionNotAllowed):
                    submit()

    def test_chart_generation(self):
        dot = fsm.chart(Review.state)
        # vertices and the edges between them use the same Enum value names
        for name in ("draft", "published", "archived"):
            self.assertIn(f'"{name}" [label="{name}"];', dot)
        self.assertIn('"draft" -> "published" [label="Publish"];', dot)
        self.assertIn('"published" -> "archived" [label="Archive"];', dot)
        self.assertNotIn("ReviewState", dot)


class TaskStatus(str, Enum):
    NEW = "new"
    RUNNING = "running"
    DONE = "done"


class AsyncStandaloneTests(unittest.IsolatedAsyncioTestCase):
    async def test_wrapped_async_transition_is_lazy_and_retryable(self):
        calls = []

        def trace(fn):
            @wraps(fn)
            def wrapper(*args, **kwargs):
                calls.append(fn.__name__)
                return fn(*args, **kwargs)

            return wrapper

        class Flow:
            state = fsm.State(str, default="new")

            @state.transition(source="new", target="running")
            @trace
            async def start(self, error=None):
                if error:
                    raise error

            @state.transition(source="running", target=fsm.RETURN_VALUE("done"))
            @trace
            async def finish(self):
                return "done"

            @state.transition(source="done")
            @trace
            def inspect(self):
                return self.state

            @state.on_success()
            def changed(self, method, source, target):
                calls.append((source, target))

        flow = Flow()
        error = ValueError("failed")
        with closing(flow.start(error)) as pending:
            self.assertEqual((flow.state, calls), ("new", []))
            with self.assertRaises(ValueError) as caught:
                await pending
        self.assertIs(caught.exception, error)
        self.assertEqual((flow.state, calls), ("new", ["start"]))
        await flow.start()
        self.assertEqual(await flow.finish(), "done")
        self.assertEqual(
            calls, ["start", "start", ("new", "running"), "finish", ("running", "done")]
        )
        self.assertEqual(flow.inspect(), "done")

    async def test_ac1_lazy_inherited_transition(self):
        calls = []

        class Base:
            state = fsm.State(TaskStatus, default=TaskStatus.NEW)

            @state.transition(source=TaskStatus.NEW, target=TaskStatus.DONE)
            async def finish(self):
                calls.append(("base", self.state))
                return 42

        class Child(Base):
            @Base.state.super()
            async def finish(self):
                calls.append(("child", self.state))
                return await super().finish.original()

        flow = Child()
        with closing(flow.finish()) as pending:
            self.assertEqual((flow.state, calls), ("new", []))
            self.assertEqual(await pending, 42)
        again = flow.finish()
        with self.assertRaises(fsm.NoTransition):
            await again
        self.assertEqual(calls, [("child", "done"), ("base", "done")])

    async def test_ac3_return_value_and_sync_hook(self):
        calls = []

        class Flow:
            state = fsm.State(int, default=1)

            @state.transition(source=1, target=fsm.State.RETURN_VALUE(0))
            async def finish(self, value):
                calls.append(self.state)
                return value

            @state.on_success()
            def changed(self, method, source, target):
                calls.append((source, target, self.state))

        flow = Flow()
        with self.assertRaises(fsm.InvalidTargetState):
            await flow.finish(2)
        self.assertEqual((flow.state, calls), (1, [1]))
        self.assertEqual(await flow.finish(0), 0)
        self.assertEqual((flow.state, calls), (0, [1, 1, (1, 0, 0)]))

    async def test_ac3_ac4_async_hook_completion_and_rollback(self):
        for outcome in ("success", "error", "cancel"):
            with self.subTest(outcome=outcome):
                entered = asyncio.Event()
                release = asyncio.Event()
                calls = []

                class Flow:
                    state = fsm.State(TaskStatus, default=TaskStatus.NEW)

                    @state.transition(source=TaskStatus.NEW, target=TaskStatus.DONE)
                    async def finish(self):
                        calls.append("body")
                        return 7

                    @state.on_success()
                    async def changed(self, method, source, target):
                        calls.append((source, target))
                        entered.set()
                        await release.wait()
                        if outcome == "error":
                            raise ValueError("hook")
                        calls.append("finished")

                flow = Flow()
                task = asyncio.create_task(flow.finish())
                task.add_done_callback(lambda _: entered.set())
                try:
                    await asyncio.wait_for(entered.wait(), 5)
                    self.assertFalse(task.done())
                    self.assertEqual(calls, ["body", ("new", "done")])
                    if outcome == "cancel":
                        task.cancel()
                    release.set()
                    if outcome == "success":
                        self.assertEqual(await task, 7)
                        self.assertEqual(flow.state, "done")
                        self.assertEqual(calls, ["body", ("new", "done"), "finished"])
                    else:
                        error = (
                            asyncio.CancelledError
                            if outcome == "cancel"
                            else ValueError
                        )
                        with self.assertRaises(error):
                            await task
                        self.assertEqual(flow.state, "new")
                finally:
                    release.set()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_ac5_order_skip_message_and_explicit_permission(self):
        calls = []
        user = object()

        class Flow:
            state = fsm.State(TaskStatus, default=TaskStatus.NEW)
            ready = False

            def first(self):
                calls.append("first")
                return True

            async def second(self):
                calls.append("second")
                return fsm.State.CONDITION(self.ready, unmet="not ready")

            def last(self):
                calls.append("last")
                return True

            async def allowed(self, actor):
                calls.append(actor)
                return False

            @state.transition(
                source=TaskStatus.NEW,
                target=TaskStatus.DONE,
                conditions=[first, fsm.this.second, last],
                permission=fsm.this.allowed,
            )
            async def finish(self):
                calls.append("body")

        flow = Flow()
        self.assertTrue(await fsm.acan_proceed(flow.finish, check_conditions=False))
        self.assertEqual(calls, [])
        self.assertFalse(await fsm.acan_proceed(flow.finish))
        self.assertEqual(calls, ["first", "second"])
        calls.clear()
        self.assertFalse(await fsm.ahas_transition_perm(flow.finish, user))
        self.assertEqual(calls, ["first", "second"])
        calls.clear()
        with self.assertRaises(fsm.TransitionConditionsUnmet) as caught:
            await flow.finish()
        self.assertEqual(caught.exception.unmet_message, "not ready")
        self.assertEqual(calls, ["first", "second"])
        self.assertEqual(flow.state, "new")
        flow.ready = True
        calls.clear()
        self.assertFalse(await fsm.ahas_transition_perm(flow.finish, user))
        self.assertEqual(calls, ["first", "second", "last", user])
        calls.clear()
        await flow.finish()
        self.assertEqual(calls, ["first", "second", "last", "body"])
        calls.clear()
        self.assertFalse(await fsm.acan_proceed(flow.finish, check_conditions=False))
        self.assertFalse(await fsm.ahas_transition_perm(flow.finish, user))
        self.assertEqual(calls, [])

    async def test_ac3_ac8_no_hook_or_competing_transition_during_body(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        class Flow:
            state = fsm.State(TaskStatus, default=TaskStatus.NEW)

            @state.transition(source=TaskStatus.NEW, target=TaskStatus.DONE)
            async def finish(self):
                entered.set()
                await release.wait()

            @state.transition(source=fsm.State.ANY)
            def inspect(self):
                calls.append("competing body")

            @state.on_success()
            def changed(self, method, source, target):
                calls.append("success")

        flow = Flow()
        task = asyncio.create_task(flow.finish())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            self.assertEqual(calls, [])
            with self.assertRaises(RuntimeError):
                flow.inspect()
            self.assertEqual(calls, [])
        finally:
            release.set()
            await task
        self.assertEqual(calls, ["success"])

    async def test_ac7_ac8_sync_result_and_same_task_nesting(self):
        class Flow:
            state = fsm.State(TaskStatus, default=TaskStatus.NEW)

            @state.transition(source=TaskStatus.NEW, target=TaskStatus.RUNNING)
            async def run(self):
                return await self.finish()

            @state.transition(source=TaskStatus.RUNNING, target=TaskStatus.DONE)
            async def finish(self):
                return self.inspect()

            @state.transition(source=TaskStatus.DONE)
            def inspect(self):
                return self.state

        flow = Flow()
        self.assertEqual(await flow.run(), "done")
        self.assertEqual(flow.inspect(), "done")



class TransitionKeywordNames(unittest.TestCase):
    """Caller keyword arguments may reuse the success hook's parameter names."""

    NAMES = ("source", "target", "descriptor", "instance")

    def test_without_hook(self):
        class Flow:
            state = fsm.State(None, default="new")

            @state.transition(source="new", target="done")
            def go(self, **kwargs):
                return kwargs

        for name in self.NAMES:
            with self.subTest(name=name):
                flow = Flow()
                self.assertEqual(flow.go(**{name: "x"}), {name: "x"})
                self.assertEqual(flow.state, "done")

    def test_hook_receives_them(self):
        seen = []

        class Flow:
            state = fsm.State(None, default="new")

            @state.transition(source="new", target="done")
            def go(self, **kwargs):
                pass

            @state.on_success()
            def changed(self, method, source, target, /, **kwargs):
                seen.append((source, target, kwargs))

        Flow().go(source="tok_visa", target="iban", descriptor="STATEMENT")
        self.assertEqual(
            seen,
            [
                (
                    "new",
                    "done",
                    {"source": "tok_visa", "target": "iban", "descriptor": "STATEMENT"},
                )
            ],
        )


if __name__ == "__main__":
    unittest.main()
