django-fsm
==========

|pypi| |python| |django| |tests|

.. |pypi| image:: https://img.shields.io/pypi/v/django-fsm.svg
   :alt: Latest release on PyPI
   :target: https://pypi.org/project/django-fsm/
.. |python| image:: https://img.shields.io/pypi/pyversions/django-fsm.svg
   :alt: Supported Python versions
   :target: https://pypi.org/project/django-fsm/
.. |django| image:: https://img.shields.io/pypi/djversions/django-fsm.svg
   :alt: Supported Django versions
   :target: https://pypi.org/project/django-fsm/
.. |tests| image:: https://github.com/viewflow/django-fsm/actions/workflows/tests.yml/badge.svg?branch=master
   :alt: Test status on master
   :target: https://github.com/viewflow/django-fsm/actions/workflows/tests.yml

``django-fsm`` lets you define a finite state machine on a Python class.
Call ``post.publish()`` to move a post from draft to published. The transition
checks the current state and your business rules before the method runs.

- **Works without Django.** Define transitions on a
  `plain Python class <Plain Python_>`_ with no third-party dependencies.
- **Integrates with Django.** Store state on a `Django model <Django models_>`_,
  check user permissions and save changes through the ORM.
- **Transitions can be sync or async.** Use the same decorator
  for ``def`` and ``async def``. Run an
  `async transition <Async transitions_>`_ with ``await``.
- **Supports recovery after a crash.** Durable transitions can record a key
  before a worker calls an external service. Use a
  `Django field <Durable Django transitions_>`_ or
  `custom storage`_ in plain Python.

Installation
------------

This version of ``django-fsm`` requires Python 3.11 or newer.

.. code-block:: console

    python -m pip install django-fsm

For Django projects, the ``django`` extra installs Django 5.2 or later.

.. code-block:: console

    python -m pip install 'django-fsm[django]'

To run the examples from this checkout, install the local package with
``python -m pip install -e '.[django]'``.

Plain Python
------------

Suppose your blog lets authors publish a draft just once. Use ``State``
to track each post and ``@state.transition`` to declare when it can
move to the next state. Define the possible states with Python's ``Enum``.

.. code-block:: python

    from enum import Enum
    from django_fsm import State

    class PostStatus(Enum):
        DRAFT = 'draft'
        PUBLISHED = 'published'

    class Post:
        state = State(PostStatus, default=PostStatus.DRAFT)

        @state.transition(source=PostStatus.DRAFT, target=PostStatus.PUBLISHED)
        def publish(self) -> None:
            pass

    post = Post()
    post.publish()
    assert post.state is PostStatus.PUBLISHED

The decorator handles the state change, so the method body can be empty.
Call ``post.publish()`` again and you'll get ``NoTransition``
because the post is already published.

Django models
-------------

Now suppose a draft needs at least 300 characters before publication.
Once it goes live, staff can hide it. In your Django app's ``models.py``,
use ``FSMField`` to store the state. The ``this`` helper lets you refer to
methods defined later in the class.

.. code-block:: python

    from __future__ import annotations

    from django.contrib.auth.models import AnonymousUser, User
    from django.db import models
    from django_fsm import FSMField, transition, this

    class BlogPost(models.Model):
        class Status(models.TextChoices):
            DRAFT = 'draft'
            PUBLISHED = 'published'
            HIDDEN = 'hidden'

        state = FSMField(choices=Status.choices, default=Status.DRAFT, protected=True)
        text: models.TextField[str, str] = models.TextField()

        @transition(field=state, source=Status.DRAFT, target=Status.PUBLISHED,
                    conditions=[this.can_publish])
        def publish(self) -> None:
            pass

        @transition(field=state, source=Status.PUBLISHED, target=Status.HIDDEN,
                    permission=this.can_hide)
        def hide(self) -> None:
            pass

        def can_publish(self) -> bool:
            return len(self.text) >= 300

        def can_hide(self, user: User | AnonymousUser) -> bool:
            return user.is_staff

With ``protected=True``, assigning to ``post.state`` directly raises
``AttributeError``. The transition checks the source state and conditions
for you. Use ``can_proceed()`` to preview those checks.

Create and apply migrations, then try this in the Django shell.
The example assumes your app is called ``articles``.

.. code-block:: python

    from articles.models import BlogPost
    from django_fsm import can_proceed

    post = BlogPost(text='x' * 299)
    assert not can_proceed(post.publish)
    post.text += 'x'
    assert can_proceed(post.publish)
    post.publish()
    post.save()
    assert BlogPost.objects.get(pk=post.pk).state == BlogPost.Status.PUBLISHED

``publish()`` changes the state in memory. ``save()`` writes it to the database.

**Check permissions before calling a transition on a user's behalf.**
A direct call to ``post.hide()`` skips the permission check. In a view,
``has_transition_perm()`` checks the state and conditions. It then calls
``can_hide()`` with the current user.

.. code-block:: python

    from django.core.exceptions import PermissionDenied
    from articles.models import BlogPost
    from django_fsm import has_transition_perm

    post = BlogPost.objects.get(pk=pk)
    if not has_transition_perm(post.hide, request.user):
        raise PermissionDenied

    post.hide()
    post.save()

Async transitions
-----------------

To publish a saved draft in one awaited call, replace ``BlogPost.publish()``
and its decorator with this async version.

.. code-block:: python

    @transition(field=state, source=Status.DRAFT, target=Status.PUBLISHED,
                conditions=[this.can_publish],
                permission='articles.change_blogpost')
    async def publish(self) -> None:
        await self.asave(update_fields=['state'])

On both Django models and plain Python classes, the transition starts
when you await it. Here it sets ``post.state`` to ``'published'`` in memory
before the method runs, so ``asave()`` writes the new state.

The ``publish_post()`` helper checks the user's permission and the
300-character rule before publishing.

.. code-block:: python

    from django.contrib.auth.models import AbstractBaseUser, AnonymousUser
    from django.core.exceptions import PermissionDenied
    from articles.models import BlogPost
    from django_fsm import ahas_transition_perm

    async def publish_post(pk: int, user: AbstractBaseUser | AnonymousUser) -> BlogPost:
        post = await BlogPost.objects.aget(pk=pk)
        if not await ahas_transition_perm(post.publish, user):
            raise PermissionDenied
        await post.publish()
        return post

Try it in an async view with a user who has the ``articles.change_blogpost``
permission. Create a fresh draft and check the saved state after publication.

.. code-block:: python

    user = await request.auser()
    draft = await BlogPost.objects.acreate(text='x' * 300)
    await publish_post(draft.pk, user)
    saved = await BlogPost.objects.aget(pk=draft.pk)
    assert saved.state == BlogPost.Status.PUBLISHED

See `Async transitions in depth <https://docs.viewflow.io/fsm/async.html>`_.

Durable Django transitions
--------------------------

A bank can accept a charge just before a worker stops. With
``FSMField(durable=True)``, a new worker can look up the original request
and finish the payment without charging the card again.

Create the payment with its final amount and keep that amount fixed.
Your app supplies two functions in ``services.py``.

- ``charge_card`` sends the operation key as the bank's idempotency key
  and returns a receipt.
- ``lookup_charge`` returns a receipt only if the bank confirms a charge
  for that key and amount. Otherwise it returns ``None`` or raises an exception.

See both functions in the `simulated bank example <tests/django_tasks/services.py>`_.

.. code-block:: python

    from __future__ import annotations

    from django.db import models
    from django_fsm import FSMField
    from .services import charge_card

    class Payment(models.Model):
        class Status(models.TextChoices):
            PENDING = "pending"
            PAID = "paid"
            FAILED = "failed"

        state_key: str | None
        state = FSMField(choices=Status.choices, default=Status.PENDING,
                         durable=True)
        amount: models.PositiveIntegerField[int, int] = models.PositiveIntegerField()
        receipt: models.CharField[str, str] = models.CharField(
            max_length=100, default="", editable=False
        )

        @state.transition(source=Status.PENDING, target=Status.PAID, results=["receipt"])
        def charge(self) -> None:
            self.receipt = charge_card(self.charge.key, amount=self.amount)

        @state.transition(source=Status.PENDING, target=Status.FAILED)
        def fail(self) -> None:
            pass

Run ``makemigrations`` and ``migrate``. Django adds ``state_version``,
``state_key`` and ``state_transition`` alongside ``state``. The annotation
``state_key: str | None`` tells type checkers about the generated key.
It is ``None`` when no operation is in progress.

Call the synchronous transition on a saved instance in autocommit mode,
outside ``transaction.atomic()``.

.. code-block:: python

    payment = Payment.objects.create(amount=2500)
    payment.charge()
    assert payment.state == Payment.Status.PAID

Reading ``self.charge.key`` commits the key before the request. On success,
the transition saves the new state, writes the fields listed in ``results``
and clears the key in one transaction. No extra ``save()`` is needed.

Your application decides when users may edit business fields. Keep the
amount and other request details fixed across attempts.

By default a transition checks and writes only its own workflow columns.
For an extra check, add ``inputs=["amount"]`` to the decorator. When saving
the key and again on completion, django-fsm compares the stored amount
with its value at the start of the attempt. A mismatch raises
``ConcurrentTransition``. By the second check, the bank may already have
accepted the charge. If the amount has changed, stop automatic recovery
and verify the original request with the bank. Never retry with a new amount.

Async payment providers
~~~~~~~~~~~~~~~~~~~~~~~

For an async client, import ``asyncio`` and replace the ``charge`` method in
``Payment`` with this version. Keep the method name so a worker can recover
an existing claim.

.. code-block:: python

    @state.transition(source=Status.PENDING, target=Status.PAID,
                      inputs=["amount"], results=["receipt"])
    async def charge(self, client) -> None:
        async with asyncio.timeout(5):
            key = await self.charge.akey()
            self.receipt = await client.charge(self.amount, key=key)

Load the payment from the write database, even when a router normally
sends reads to a replica.

.. code-block:: python

    from django.db import router

    payments = Payment.objects.using(router.db_for_write(Payment))
    payment = await payments.aget(pk=payment_id)
    await payment.charge(client)

The first ``await self.charge.akey()`` commits the claim. The provider runs
outside the database transaction. A second transaction saves the receipt
and the paid state together. Declare result fields in ``results``.

Keep ``akey()`` and reads of ``self.state`` in the task running the transition.
On Python 3.11, ``asyncio.wait_for(self.charge.akey(), 5)`` creates a separate
task and raises ``RuntimeError``. Use ``asyncio.timeout()`` inside the transition
as above, or wrap the entire transition in ``asyncio.wait_for()``. If a
synchronous transition calls ``asyncio.run()``, read any required state or
key first and pass those values to the coroutine.

A full ``await self.asave()`` inside the transition raises ``RuntimeError`` because
it reads the active field from another thread. The same applies to reading
``self.state`` inside an application call to ``sync_to_async()``. Read the
value in the owning task and pass it to the synchronous function.

Keep SQL guard factories and ``@charge.commit`` hooks synchronous. The hook
runs in the completion transaction and can use the synchronous Django ORM.
A synchronous ``transaction.on_commit()`` callback can start the next
transition once the new state is committed. For an async next step, await
the first transition and then await the next one in the worker.

Give each task its own model instance. If cancellation interrupts a database
write, django-fsm waits for the transaction to commit or roll back, including
when ``asyncio.run()`` cancels pending tasks at shutdown. This wait can exceed
the asyncio timeout. On PostgreSQL, set ``lock_timeout`` and ``statement_timeout``
on the worker's database connection to limit lock waits and query duration.

A timeout can leave a committed key even if the provider never received
the request. Reload the row from the write database before deciding how to
recover. For the decisions in `Recovering after a crash`_, use
``await payment.charge.areconcile(key)`` for confirmed success,
``await payment.charge.areconcile(key, via=payment.fail)`` for a confirmed
decline, or ``await payment.charge.aretry(key, client)`` for a safe retry.

For a new charge, ``await ahas_transition_perm(payment.charge, user)``
checks availability, conditions and permission. It returns ``False`` while
a key is active. To check just the permission declared for the current
state, use ``await payment.charge.ahas_perm(user)`` or, in synchronous code,
``payment.charge.has_perm(user)``. Your application decides who may retry
or reconcile a payment. Recovery calls do not check user permissions.

Finding work
~~~~~~~~~~~~

A worker can periodically scan the write database for pending payments
without an active key. If two workers pick the same payment, only one
can claim that version. This worker uses the synchronous ``charge()`` method.

.. code-block:: python

    from django.db import router
    from django_fsm import ConcurrentTransition
    from .models import Payment

    def charge_pending() -> None:
        payments = Payment.objects.using(router.db_for_write(Payment))
        ready = Payment.state.ready(Payment.Status.PENDING)
        for payment in payments.filter(ready).iterator():
            try:
                payment.charge()
            except ConcurrentTransition:
                continue  # Discard this stale instance.

For the async version of ``charge()``, pass the client and await each call.

.. code-block:: python

    async def charge_pending(client):
        payments = Payment.objects.using(router.db_for_write(Payment))
        ready = Payment.state.ready(Payment.Status.PENDING)
        async for payment in payments.filter(ready).aiterator():
            try:
                await payment.charge(client)
            except ConcurrentTransition:
                continue

Recovering after a crash
~~~~~~~~~~~~~~~~~~~~~~~~

Look for unfinished requests on the write database. Once the original
worker has stopped, have one recovery worker reload the payment. If the
bank confirms the charge, use the receipt it returns.

.. code-block:: python

    from django.db import router
    from .services import lookup_charge

    unfinished = Payment.objects.using(router.db_for_write(Payment)).filter(
        state_transition="charge", state_key__isnull=False,
    )
    payment = unfinished.get(pk=payment_id)
    key = payment.state_key
    assert key is not None
    receipt = lookup_charge(key, amount=payment.amount)
    if receipt:
        payment.receipt = receipt
        payment.charge.reconcile(key)

``reconcile()`` saves the verified receipt and paid state without running
``charge()`` again. If the lookup raises or returns no receipt, the key
stays active. A missing receipt alone leaves the outcome unknown.

- If the bank explicitly confirms a decline for this key, record it with
  ``payment.charge.reconcile(key, via=payment.fail)``.
- If the outcome is unknown and the bank still deduplicates this key,
  you can resend the original request with ``payment.charge.retry(key)``.
- If the outcome is unknown and you lack that guarantee, leave the key
  active and check again later.

Run ``python -m tests.checkout.demo`` from the repository root to see a
worker resume after a crash. The demo uses temporary databases and a
simulated service. The `marketplace example <tests/marketplace/models.py>`_
shows how to validate an order and record related payouts.
See `Durable Django transitions <https://docs.viewflow.io/fsm/durable.html>`__
for related writes, concurrent edits, recovery and worker examples.

Chaining durable transitions
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Suppose an order counts as paid only after a second service accepts the
receipt. Give each request its own transition and idempotency key. The
worker calls the transitions in sequence because a durable ``FSMField``
rejects nested transitions on the same field. Have ``publish_receipt()``
raise an exception unless the service acknowledges the receipt.

.. code-block:: python

    from __future__ import annotations

    from django.db import models
    from django_fsm import FSMField
    from .services import charge_card, publish_receipt

    class Order(models.Model):
        state = FSMField(default="pending", durable=True)
        amount: models.PositiveIntegerField[int, int] = models.PositiveIntegerField()
        receipt: models.CharField[str, str] = models.CharField(max_length=100, default="")

        @state.transition(source="pending", target="charged",
                          inputs=["amount"], results=["receipt"])
        def capture(self) -> None:
            self.receipt = charge_card(self.capture.key, amount=self.amount)

        @state.transition(source="charged", target="paid", inputs=["receipt"])
        def publish(self) -> None:
            publish_receipt(self.publish.key, receipt=self.receipt)

    def process(order: Order) -> None:
        if order.capture.can_proceed():
            order.capture()
        if order.publish.can_proceed():
            order.publish()

Inside ``capture()``, ``self.state`` already reads ``"charged"``. The database
still holds ``"pending"`` until the transition commits ``"charged"`` and the
receipt together. If the worker stops between calls, a scan with
``Order.state.ready("charged")`` finds the order. Calling ``process(order)``
on the reloaded row skips the charge and publishes the receipt.

If the worker stops during publication with an active ``order.state_key``,
both ``can_proceed()`` checks return ``False``. Use that key with
``order.publish.reconcile(key)`` if the service confirms acceptance, or
``order.publish.retry(key)`` if it still deduplicates the same request.
See `Recovering after a crash`_.

Custom storage
~~~~~~~~~~~~~~

For plain Python or an existing storage schema, use ``State(..., durable=True)``.
Supply a getter that returns ``StateData`` and a setter that checks the
previous record and commits the new one in a single conditional write.
The same ``key``, ``retry()`` and ``reconcile()`` APIs apply.
See `Custom storage with State <https://docs.viewflow.io/fsm/persistence.html>`_.

Run ``python -S -m tests.durable.payment_recovery`` without Django.
Explore the examples in the repository.

- `SQLite store <tests/durable/durable_payment.py>`_
- `Recovery decisions <tests/durable/payment_recovery.py>`_
- `Payment and notification flow <tests/durable/payment_flow.py>`_

Async transitions with custom storage
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

For an async provider, declare an ``async def`` transition on a standalone
``State``. The call starts when you await it. Await ``akey()`` in the task
running the transition before sending the request. The same rules for
tasks and timeouts apply as in `Async payment providers`_.

.. code-block:: python

    class Webhook:
        state = State(str, default="ready", durable=True)

        # Supply a getter and a conditional setter as above.

        @state.transition(source="ready", target="sent")
        async def send(self, client) -> None:
            key = await self.send.akey()
            await client.post("order-42-paid", key=key)

The first ``await self.send.akey()`` commits the claim. Repeated calls in
the same attempt return that key. Each task needs its own instance.
Workers using the same storage can recover each other's ``StateData``
records, even if one worker uses synchronous transitions.

After the original worker stops, reload the record and check the outcome.

- For confirmed delivery, use ``await webhook.send.areconcile(key)``.
  For a confirmed rejection, pass a local transition as ``via=``.
- If the receiver still deduplicates the same payload by key, use
  ``await webhook.send.aretry(key, client)``. This reruns the conditions
  and renews the claim before sending.
- If delivery is uncertain and retry is unsafe, leave the claim open.

An async transition can await a getter, setter, condition, target resolver
or success hook. Synchronous callbacks run on the event loop, so keep them
nonblocking. Synchronous transitions require synchronous callbacks.
With an async getter, read the stored state with
``await Webhook.state.aget(webhook)``. Inside the transition, ``self.state``
reads the live target without I/O. Use ``await acan_proceed(webhook.send)``
and ``await ahas_transition_perm(webhook.send, user)`` for async checks.
During recovery, ``await webhook.send.alabel()`` and
``await webhook.send.ahas_perm(user)`` read the label and check the
declared permission even while a key is active.

Cancellation before the claim leaves the record unchanged. If the caller
is cancelled, it waits for a running setter to finish. At event loop shutdown
the setter itself can also be cancelled. A custom adapter that delegates
work to a thread must handle that cancellation and wait for its write to
settle. Give storage operations their own timeouts.

For external storage, always supply a ``@state.getter()`` that reads the
committed record. A setter can commit and then raise ``CancelledError``.
Without a getter, the instance only records writes whose setter returned
successfully and can still show the previous state or key after shutdown.

A cancelled claim can leave a key with no request sent. If cancellation
arrives during completion, the result can commit while ``on_success`` is
skipped. Skipped hooks are never replayed. Failure or cancellation in a
success hook leaves the result committed. Reload before deciding how to
recover.

Run ``python -S -m tests.durable.async_webhook`` to see a
`second worker recover a lost acknowledgement <tests/durable/async_webhook.py>`_.

Type checking transitions
-------------------------

mypy and Pyright preserve the parameters and return type of an annotated
transition. With ``durable=True``, ``retry()`` and ``aretry()`` take the original
arguments after a positional string key. Both checkers still validate
arguments when the return type is ``Any``. If a method reads its own key
(for example, ``return self.charge.key``), annotate its return type so
Pyright can resolve the reference.

A transition passed as ``via`` must be callable without arguments.
``reconcile()`` requires a synchronous transition. ``areconcile()`` accepts
either a synchronous or an async transition.
Pyright 1.1.414 can miss a required argument if it has already checked a
recovery method with the same signature except for a default value.

If you use the Django mypy plugin, install ``django-stubs>=6.1.3``.
Older plugins can report ``"str" not callable`` on valid transitions.

For Django recovery methods, use ``@state.transition(...)`` or
``@transition(field=state, ...)`` in the model body. With ``field="state"``,
both checkers preserve the call signature but reject ``key``, ``retry()``
and ``reconcile()``, even if the named field is durable. Pass the field
object so the checker can see ``durable=True``. In a subclass you can
also use ``@BasePayment.state.transition(...)``.

An ``@charge.commit`` hook receives just the model instance.
Both checkers reject extra required arguments and hooks on ordinary
fields. With a field name, they allow the hook because Django resolves
the field when it binds the transition.

Subclasses of ``State`` and ``FSMField`` inherit the ordinary transition
API for type checking. If your subclass always uses durable transitions,
declare that in its base class and still pass ``durable=True`` at runtime.

.. code-block:: python

    from django_fsm import FSMField
    from django_fsm.transitions import DurableFieldDecorator

    class PaymentField(FSMField[DurableFieldDecorator]):
        pass

    state = PaymentField(default="pending", durable=True)

For plain Python, use ``State[DurableDecorator]`` with ``DurableDecorator``
from ``django_fsm.transitions``.

Django admin, Viewflow and REST
-------------------------------

For Django admin and Viewflow viewsets, install ``django-viewflow``.
Both integrations use ``flow_state`` to find the available actions.

- For an ordinary field like ``BlogPost.state``, define actions on a
  `separate flow class <https://docs.viewflow.io/fsm/models.html#flow-class>`_
  and use that class's ``State``.
- For a field with ``durable=True``, use the model field directly.

For example, the `checkout model <tests/checkout/models.py>`_ has a durable
field. Staff can enter a note when reserving stock in Django admin.
Django commits the note before starting the transition.

.. code-block:: python

    from django.contrib import admin
    from django.http import HttpRequest
    from django_fsm.admin import FlowAdminMixin
    from .models import Checkout

    @admin.register(Checkout)
    class CheckoutAdmin(FlowAdminMixin, admin.ModelAdmin):
        flow_state = Checkout.state

        def get_transition_fields(
            self, request: HttpRequest, obj: Checkout, slug: str
        ) -> list[str]:
            return ["note"] if slug == "reserve" else []

Staff need the permission declared on the transition and permission to
change the order in Django admin.

See `Django admin <https://docs.viewflow.io/fsm/admin.html>`_ for ``FlowAdminMixin``
and `Viewflow viewsets <https://docs.viewflow.io/fsm/viewset.html>`_ for
``FlowViewsMixin``.

For `Django REST Framework <https://docs.viewflow.io/fsm/rest.html>`_,
install ``django-fsm[rest]``. ``FlowRESTMixin`` lists and runs ordinary
synchronous transitions on a flow class without requiring ``django-viewflow``.

Transition options
------------------

- Accept several source states or use a wildcard. Add conditions and
  permissions to control when each action is available.
  See `Transition options <https://docs.viewflow.io/fsm/options.html>`__.
- On Django models, use ``GET_STATE`` to choose a target before the method
  runs or ``RETURN_VALUE`` to choose it from the result. See
  `Model fields <https://docs.viewflow.io/fsm/fields.html>`_.
- `Visualize the state machine <https://docs.viewflow.io/fsm/visualization.html>`_
  to see which transitions connect your states.

Upgrading from django-fsm 3.x
-----------------------------

For a fixed target, 3.x changed the state after the method returned.
Since 5.0, the state changes **before the method body runs**.
Code that reads ``self.state`` inside the method sees the target state.

If the method raises, django-fsm restores the source state in memory
unless you specify an ``on_error`` state. Database writes and external
side effects remain.

If an ordinary synchronous transition and ``save()`` must roll back together,
wrap both calls in Django's ``transaction.atomic()``. Durable transitions
manage their own commits. Call them outside ``transaction.atomic()``.

Documentation and contributing
------------------------------

- `User guide <https://docs.viewflow.io/fsm/index.html>`_
- `API reference <https://docs.viewflow.io/fsm/api.html>`_
- `Contributing and development <https://github.com/viewflow/django-fsm/blob/master/CONTRIBUTING.rst>`_

License
-------

**Commercial use and distribution are allowed.** ``django-fsm`` is licensed
under the `GNU AGPL v3 or later <https://github.com/viewflow/django-fsm/blob/master/LICENSE>`_
with the `Viewflow Library Exception <https://github.com/viewflow/django-fsm/blob/master/LICENSE_EXCEPTION>`_.

You can link your application to an unmodified copy of ``django-fsm``
or combine the two and distribute the result. The exception permits
this even when your separate application code uses a proprietary license
or another license incompatible with the AGPL. This permission depends
on keeping the library's source code unchanged.

If you modify ``django-fsm`` and users interact with your modified version
over a network, check `section 13 of the AGPL <https://github.com/viewflow/django-fsm/blob/master/LICENSE#L540-L551>`_.
Where it applies, the exception lets you provide the Corresponding Source
of your modified version on explicit request. You then have 15 days from
receipt of each request to give that user access.
