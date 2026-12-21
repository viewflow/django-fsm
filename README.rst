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
- **Supports sync and async transitions.** On either kind of class, use
  the same decorator for ``def`` and ``async def``. Run an
  `async transition <Async transitions_>`_ with ``await``.

Installation
------------

.. code-block:: console

    python -m pip install django-fsm

For Django projects, the ``django`` extra installs Django 5.2 or later.

.. code-block:: console

    python -m pip install 'django-fsm[django]'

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
        def publish(self):
            pass

    post = Post()
    post.publish()
    assert post.state is PostStatus.PUBLISHED

The decorator handles the state change, so the method body can be empty.
Call ``post.publish()`` again and you'll get ``NoTransition``
because the post is already published.

Recovering after a crash
------------------------

For Django models see `Durable Django transitions`_ for built-in storage.

A provider can accept a payment just before your worker stops. To recover,
save the pending payment and its amount before scheduling work. Give each
external operation its own synchronous transition. The first read of
``self.charge.key`` calls your setter before the provider receives
the request.

.. code-block:: python

    from enum import Enum
    from django_fsm import State, StateData

    class PaymentStatus(str, Enum):
        PENDING = 'pending'
        PAID = 'paid'
        FAILED = 'failed'

    class Payment:
        state = State(PaymentStatus, default=PaymentStatus.PENDING, durable=True)

        def __init__(self, store, pk, amount, record, receipt=None):
            self.store, self.pk = store, pk
            self.amount, self.record, self.receipt = amount, record, receipt

        @state.getter()
        def read(self):
            return self.record

        @state.setter()
        def save(self, previous: StateData, current: StateData, transition: str):
            self.store.save(self, previous, current, transition)
            self.record = current

        @state.transition(source=PaymentStatus.PENDING, target=PaymentStatus.PAID)
        def charge(self, provider):
            self.receipt = provider(self.charge.key, self.amount)

        @state.transition(source=PaymentStatus.PENDING, target=PaymentStatus.FAILED)
        def fail(self):
            pass

Initialize a new row with ``StateData(PaymentStatus.PENDING)``. When loading
a row, convert the stored string back with ``PaymentStatus(row.state)``.
With ``durable=True``, the setter receives two immutable snapshots and
the name of the method making the write. ``StateData.transition`` identifies
the method that claimed the active key. Both fields clear on completion.
For example, when ``charge.reconcile(key, via=payment.fail)`` completes,
``previous.transition`` is ``"charge"``, ``current.transition`` is ``None``
and the setter receives ``"fail"`` as its last argument.
Ordinary states keep their existing ``setter(self, value)`` signature.

- Match the row ID, immutable amount and the ``value``, ``version``,
  ``key`` and ``transition`` from ``previous``. Raise on conflict.
- Save ``current`` on every write. Use ``current.value`` for the database
  state column. It is the state itself, so a ``str`` enum such as
  ``PaymentStatus`` stores its text. For a plain ``Enum``, store
  ``current.value.value``. The live ``self.state`` can already be ``PaymentStatus.PAID`` while
  ``current.value`` is still ``PaymentStatus.PENDING``.
- When ``current.key is not None``, commit the claim before returning.
  On completion ``current.key is None``. Save the receipt in the same
  transaction as a successful ``'charge'`` completion.
- Validate the result in the setter before the completion write, for
  example that a successful ``'charge'`` has a receipt. The body, ``retry``
  and ``reconcile`` all complete through it, and ``reconcile`` never runs the
  body. Raising keeps the key for another attempt. A completed operation
  cannot be reconciled later.

With a custom getter, update its backing record only after the commit
succeeds. A failed setter is never called again to undo the write.
Without a getter, the library caches the snapshot on the instance after
the setter returns. Use a getter to load existing records after restart.

In Django, run durable transitions in autocommit mode outside request transactions.
Use ``transaction.atomic(durable=True)`` inside the setter.
An enclosing transaction can roll back the claim after the provider receives
the request. Admin and Viewflow actions run the transition after the form
commits. The REST mixin excludes durable actions.

Custom integrations can inspect a bound transition's ``is_async`` and
``is_durable`` flags without loading state. For example,
``payment.charge.is_durable`` reflects the state's ``durable=True``
setting. Use ``can_proceed()`` to check whether the current state and
conditions allow the transition.

Scan pending rows with no active key. Call
``payment.charge(provider)`` for each fresh row. A claimed row may belong to a
live worker. A competing retry can advance the version and invalidate that
worker's completion. Run recovery separately after establishing ownership,
for example after the original process exits. Expiry of a worker lease
alone says nothing about the provider's outcome.

Reload the row and read ``key = payment.record.key``. With an active key a
direct call raises ``RecoveryRequired``. Use this stored key to identify the
operation when calling ``retry`` or ``reconcile``.

Inside ``charge()``, always read ``self.charge.key`` before sending the request,
including on retry. The first read in each attempt calls the setter to claim
or renew the key. Reading ``self.record.key`` skips that conditional write.
If a retry never reads ``self.charge.key``, the library detects the omission
only after the method returns, when the request may already have been sent.

Choose a recovery action based on the receiver's evidence.

- Call ``payment.charge.retry(key, provider)`` only if the receiver still
  deduplicates that key or you have proved no attempt succeeded or can still
  succeed. A timeout alone leaves the outcome unknown.
- If the provider confirms the payment, verify the reference, amount, currency
  and recipient. Assign ``payment.receipt`` and call
  ``payment.charge.reconcile(key)``. This commits a fixed target without
  running the body or rechecking admission conditions.
- A missing lookup result can mean the request is still in flight. Only
  for a definitive decline, call
  ``payment.charge.reconcile(key, via=payment.fail)``. Its conditions and
  method run before a single write records the failure and clears the claim.
  The method must take no additional arguments and perform no external work.
  It may call nested local transitions on the same ``State`` of this instance.
  They commit together and cannot claim another key or reenter the
  interrupted operation.
  The setter receives ``transition == 'fail'``. Only save a new
  receipt on successful payment.
- If ``charge`` uses ``State.RETURN_VALUE(PaymentStatus.PAID, PaymentStatus.FAILED)``, pass
  the verified outcome directly, for example
  ``payment.charge.reconcile(key, PaymentStatus.FAILED)``. The usual target validation
  applies. For ``State.GET_STATE``, also pass the verified target. The
  resolver is skipped and the declared ``states`` are checked. A fixed
  target cannot be overridden this way.
- If the outcome is unclear, leave the claim active. The worker will skip
  this row. Track manual review in your application and reload the row by ID
  when the provider confirms the outcome.

For a confirmed reminder declared as ``awaiting`` to ``awaiting`` or with
no target, ``invoice.remind.reconcile(key)`` closes the operation and
leaves the invoice awaiting payment. Save a field such as the next reminder
date in the same write so the worker can distinguish the next delivery.

The same holds for any outcome that stays in the original state, whether
selected through ``via``, ``RETURN_VALUE`` or ``GET_STATE``. It closes the
operation, and the row becomes eligible for new work again.

Only an active operation can be recovered. Completion clears the key and
transition name. Calling ``retry`` or ``reconcile`` with a closed or unknown
key raises ``RecoveryConflict``, even when the
reported outcome matches. Reload the row and check its state and receipt
before deciding what to do. Local assignments survive a failed write.

If you need an audit trail or duplicate job detection, save the key from
``previous.key`` alongside the outcome in the completion transaction.
Catch ``RecoveryRequired`` and ``RecoveryConflict`` before their base class
``TransitionNotAllowed`` so workers can flag incidents for review.

Transition names identify saved operations. Before renaming or removing a
method, stop new claims and resolve open ones, including those under manual review.
Durable transitions are synchronous. Declaring an ``async def`` or
generator transition on a durable ``State`` raises ``TypeError``, also
behind a ``functools.wraps`` decorator, and so does an ``async def`` or
generator getter, setter, success hook, condition or ``GET_STATE`` resolver.
A call that still returns an awaitable or a generator, such as a ``this.*``
condition, raises ``TypeError`` before anything is written. Permissions may
stay async for ``ahas_transition_perm()``.

On the same instance and ``State``, a transition that claims a key cannot
run nested transitions before or after the claim. ``reconcile`` commits
only the declared target and cannot replay nested state changes.
On a standalone ``State``, local transitions can nest and commit together,
including during recovery with ``via``.

Each durable ``State`` on an object has its own operation key and commits
independently. If ``charge()`` calls ``ship()`` on a different ``State`` and
then fails, the shipment may already have committed. Retrying ``charge()``
can start another shipment with a new key if ``ship()`` is still eligible.

Coordinate these operations in the worker. After a restart, reload the
order and check both states. For example, start shipping only when payment
is committed as paid and delivery is still pending with no active key.

Change a durable state only through transitions. Outside a transition,
``State.set`` accepts only the current value and raises ``RecoveryRequired``
while an operation is active.
Load a separate instance in each thread or worker and let the conditional
write coordinate them.
While a transition runs, any access from another thread, reads included,
raises ``RuntimeError``.

Register each hook once per shared ``State``. The decorators
``@state.getter()``, ``@state.setter()`` and ``@state.on_success()`` each store
a function on that ``State``. Overriding the method in a subclass leaves the
registered function in place. Decorating a replacement on the same
``State`` changes the hook for every class that shares it. To customize
behavior in a subclass, have the hook call a method on ``self`` and
override that method.

The success hook receives the transition's keyword arguments. It runs after
the commit, so declare its own parameters positional-only. Then a keyword
argument named ``source`` or ``target`` cannot collide with them:
``def changed(self, method, source, target, /, **kwargs)``.
Recovery calls the hook without the original keyword arguments, so give any
it needs a default. When one hook raises, the others still run, and the first
error is raised after them.

Run ``python -S -m tests.durable.payment_recovery`` to see how a
confirmed decline survives a crash and a second worker scan.
Run ``python -S -m tests.durable.payment_flow`` from the checkout to
see a worker resume after a crash.

See the `SQLite store <tests/durable/durable_payment.py>`_,
`recovery decisions <tests/durable/payment_recovery.py>`_,
`payment and notification flow <tests/durable/payment_flow.py>`_ and
`Django marketplace with durable fields <tests/marketplace/models.py>`_
for complete examples.

Django models
-------------

Now suppose a draft needs at least 300 characters before publication.
Once it goes live, staff can hide it. In your Django app's ``models.py``,
use ``FSMField`` to store the state. The ``this`` helper lets you refer to
methods defined later in the class.

.. code-block:: python

    from django.db import models
    from django_fsm import FSMField, transition, this

    class BlogPost(models.Model):
        class Status(models.TextChoices):
            DRAFT = 'draft'
            PUBLISHED = 'published'
            HIDDEN = 'hidden'

        state = FSMField(choices=Status.choices, default=Status.DRAFT, protected=True)
        text = models.TextField()

        @transition(field=state, source=Status.DRAFT, target=Status.PUBLISHED,
                    conditions=[this.can_publish])
        def publish(self):
            pass

        @transition(field=state, source=Status.PUBLISHED, target=Status.HIDDEN,
                    permission=this.can_hide)
        def hide(self):
            pass

        def can_publish(self):
            return len(self.text) >= 300

        def can_hide(self, user):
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

Durable Django transitions
--------------------------

Set ``durable=True`` to recover interrupted operations by key. The field
checks the state, version, key and transition name on each transition
write. It commits the new state and declared results together.

Your application decides which business fields may change in each state
and enforces those rules when writing them. It also supplies the key to
the external service, decides when a retry is safe and verifies the
outcome before reconciliation.

The simplest workflow creates a payment with its final amount. From then
on, only transitions change the row. The application keeps ``amount`` fixed,
so ``charge`` can omit ``inputs`` and declare just the receipt it writes.

.. code-block:: python

    from django.db import models
    from django_fsm import FSMField
    from .services import charge_card

    class Payment(models.Model):
        class Status(models.TextChoices):
            PENDING = "pending"
            PAID = "paid"
            FAILED = "failed"

        state = FSMField(choices=Status.choices, default=Status.PENDING,
                         durable=True)
        amount = models.PositiveIntegerField()
        receipt = models.CharField(max_length=100, default="", editable=False)

        @state.transition(source=Status.PENDING, target=Status.PAID, results=["receipt"])
        def charge(self):
            self.receipt = charge_card(self.charge.key, amount=self.amount)

        @state.transition(source=Status.PENDING, target=Status.FAILED)
        def fail(self):
            pass

Put the provider call in your app's ``services.py``. The ``charge_card``
function sends the operation key to the provider for deduplication and
returns a receipt on success. See ``tests/django_tasks/services.py`` for
a runnable example with a simulated bank.

Run ``makemigrations`` and ``migrate``. Existing rows keep their state.
Django adds ``state_version`` (initially zero), nullable ``state_key`` and
``state_transition`` columns and an index on state and key. Each durable
field gets its own prefix. The first read of ``self.charge.key`` commits a
claim before the request. A successful return commits the receipt and paid
state together and clears the claim. No extra ``save()`` is needed.

Run a worker from a management command, Celery or Django Tasks. Schedule
periodic scans so a crash between commit and enqueue cannot lose work.
Load the row from the write database in autocommit mode, outside request
transactions.

.. code-block:: python

    from django_fsm import ConcurrentTransition

    def charge_pending():
        ready = Payment.state.ready(Payment.Status.PENDING)
        for payment in Payment.objects.filter(ready):
            try:
                payment.charge()
            except ConcurrentTransition:
                continue  # Discard the stale instance.

Inspect ``Payment.objects.filter(state_key__isnull=False)`` separately.
Establish recovery ownership first, then reload the row. The key identifies
the request. The method name in ``state_transition`` identifies the operation
to recover. Several transitions can start from the same state.

For a lost reply, ask the provider for the original outcome. In the example,
``lookup_charge`` returns a receipt only if the bank confirms a charge for
that key and amount. If verification raises, the operation stays open.

.. code-block:: python

    from .services import lookup_charge

    payment = Payment.objects.get(pk=payment_id)
    if payment.state_transition == "charge" and payment.state_key:
        key = payment.state_key
        payment.receipt = lookup_charge(key, amount=payment.amount)
        payment.charge.reconcile(key)

Reconciliation writes the declared receipt and paid state together without
sending a second charge. See ``tests/django_tasks/models.py`` and
``tests/django_tasks/services.py`` for the complete example.

- For a confirmed decline, call
  ``payment.charge.reconcile(key, via=payment.fail)``.
- To retry while the provider still deduplicates this request, call
  ``payment.charge.retry(key)``.
- Leave unknown outcomes active. A timeout alone cannot establish failure.

See `Recovering after a crash`_ for the full recovery contract and custom
storage with ``State``. Durable transitions run synchronously without
Django transition signals or ``on_error``.

A nested transition on the same durable field of the same instance raises
``TransitionNotAllowed`` before the nested method runs. Call transitions
in sequence so each can apply its own guards and commit hook.
Use a regular method for shared logic. Separate fields commit independently.

Choosing fields and writing related rows
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

By default a transition checks the primary key, state, version, operation
key and method name. It writes only its own four workflow columns. Both
decorator forms accept two optional lists of local field names.

- ``inputs=["amount"]`` compares the stored amount with its value at the
  start of this attempt on claim, renewal and completion. A mismatch raises
  ``ConcurrentTransition``. This check cannot prevent other writes or
  recover the original amount on retry. Keep request inputs stable
  between attempts.
- ``results=["receipt"]`` writes the current receipt on completion, including
  retry and reconciliation. Claims and renewals leave results untouched.
  Only the completing method's results apply when using ``via=``.

Both lists default to empty. A result is always written, even if its value
hasn't changed. Listing a result alone adds no comparison. Give each result
a single writer or add an explicit check for competing edits. Assignments to
other attributes stay in memory.

.. code-block:: python

    @state.transition(source=Status.PENDING, target=Status.PAID,
                      inputs=["amount"], results=["receipt"])
    def charge(self):
        self.receipt = charge_card(self.charge.key, amount=self.amount)

    @charge.commit
    def create_invoice(self):
        if not self.receipt.strip():
            raise ValueError("Missing payment receipt")
        Invoice.objects.using(self._state.db).create(payment=self, receipt=self.receipt)

With ``only()``, load ``state``, ``state_version``, ``state_key`` and
``state_transition`` together, plus the declared inputs. Load or assign
each declared result before completion. Use concrete values. For a file,
the value is its name in storage. Save uploads before the transition.
To remove a file, clear its name in a declared result. Schedule deletion
from storage after commit so a rollback leaves the original file intact.

Inputs use database equality. On SQLite, differences in the stored text
of JSON or timestamps can cause a conflict. Choose inputs with a stable
representation. Django loads both SQL ``NULL`` and a top-level JSON ``null``
as Python ``None``, so a JSON input with that value matches either one.
A fresh attempt reads its own inputs from the instance.

The optional commit hook runs inside the completion transaction, including
retry and reconciliation. It sees the target in ``self.state``. The next
version is ``self.state_version + 1``. Use the hook to validate results
and write related rows on the same database. Raising rolls back the
completion and related writes together. Keep network calls outside the
hook. Insert an outbox row for notifications that must survive a crash.
Do not refresh the transitioning instance in the hook. Its new version
becomes visible on commit. To run another transition on the same instance,
register ``transaction.on_commit(self.publish, using=self._state.db)`` in
the hook. If the callback raises, the first transition remains committed.

Automatic comparison covers one table with a single primary key. Use
local names such as ``order_id``. A foreign key does not freeze its parent.

Use ``conditions`` to decide whether a transition can start. A failed
condition makes ``can_proceed()`` false and a call raises
``TransitionConditionsUnmet``. A retry checks conditions again. Verified
reconciliation skips them because the external effect already happened.

Use ``guards`` when a related row must still match at write time. For
example, a payout worker may hold a cached copy of the order. The marketplace
example passes a bank client directly to the transition.

.. code-block:: python

    def can_transfer(self):
        return not self.transfer_id and bool(self.order.charge_id)

    def captured_charge(self):
        return models.Exists(Order.objects.filter(
            pk=models.OuterRef("order_id"), charge_id=self.order.charge_id,
        ))

    @state.transition(source="pending", target="transferred",
                      inputs=["order_id", "amount"], results=["transfer_id"],
                      conditions=[can_transfer], guards=[captured_charge])
    def transfer(self, bank):
        self.transfer_id = bank.transfer(
            self.transfer.key, amount=self.amount, charge_id=self.order.charge_id,
        )

Each guard returns a ``models.Exists`` expression. Django combines them
with ``AND`` in the same conditional update on claim, renewal and completion,
including reconciliation. Reference only local columns in ``OuterRef``.
A failed match raises ``ConcurrentTransition``. These checks are separate
from the ``can_proceed()`` preview. They do not lock a parent across a
provider request.

Saving and reloading models
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Django saves business fields as usual. A durable field accepts its current
value during ``full_clean()`` and rejects direct changes. On an UPDATE,
django-fsm excludes the durable state, version, key and transition name.
Queryset updates, bulk updates and raw SQL bypass this protection.

Listing a workflow column in ``save(update_fields=...)`` raises ``ValueError``.
The state field itself has one exception. If an ``FSMField`` subclass
overrides ``pre_save()``, Django adds it to ``update_fields`` automatically
in ``update_or_create()``. In that case ``save()`` ignores the state field
even when you list it explicitly.

An active operation belongs to one row. Copying a row with an active key
or transition name raises ``ValueError`` on insert, including ``bulk_create()``.
For a separate payment, create a new instance with its own request data.
Recover an interrupted charge on the original payment.

``loaddata`` loads all four workflow columns from the fixture when it
inserts a row. If the primary key already exists, it updates business
fields but keeps the stored state, version, key and transition name.
For example, a fixture can replace a receipt while a charge is still
pending. To restore the full workflow from a fixture, load it into an
empty table.

A stale ``save()`` can overwrite a receipt or other business data.
``editable=False`` hides a field from model forms but a full save still
writes it. If staff can edit a note in any state, use
``order.save(update_fields=["note"])``. This limits which columns Django
writes. It does not check the state. See ``tests/checkout/test_admin.py``
for form and serializer examples.

Transitions use a conditional SQL update and skip field ``pre_save()``
methods, including ``auto_now``. Assign a timestamp and list it in
``results`` if the transition should save it. Any ``save()`` in the
transition body is a separate application write. Reload after errors,
conflicts or rollbacks before reusing an instance.

Use a concrete model with a single table and a single primary key. Proxy
models, proxy states and multi-table inheritance are unsupported. For
other layouts, use ``State`` with custom storage.

Restricting edits by state
~~~~~~~~~~~~~~~~~~~~~~~~~~

Suppose staff may edit a note only until stock reservation starts. A
worker can start the reservation between a check of ``order.state`` and
``order.save()``. Put the check in the same SQL statement as the edit.

.. code-block:: python

    from django.core.exceptions import ValidationError
    from .models import Checkout

    def edit_note_before_reservation(order_id, note):
        editable = Checkout.objects.filter(Checkout.state.ready("new"), pk=order_id)
        if not editable.update(note=note):
            raise ValidationError("Order is no longer editable.")

``ready("new")`` requires both ``state="new"`` and ``state_key IS NULL``.
During a reservation the state is still ``"new"``, but the worker has
already claimed a key. The update then matches zero rows. Apply this
rule wherever your application allows the edit. See ``tests/checkout/test_sqlite.py``
for examples before, during and after reservation.

If you need to validate and save in separate steps, load the row with
``select_for_update()`` inside ``transaction.atomic()``. Check the state
and key on the locked row and save before leaving the transaction.
PostgreSQL supports this lock. SQLite ignores ``select_for_update()``.

To reject a form after any workflow change, even a return to the same
state, also check the ``state_version`` shown when the form opened.
Ordinary edits do not advance this version. See ``tests/checkout/admin.py``
for a version check inside Django admin's POST transaction.

Start a transition from a button
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

With Viewflow installed, use ``FlowAdminMixin`` or ``FlowViewsMixin`` and
set ``flow_state`` to the durable model field or a separate flow's ``State``.
Give the transition a permission and use ``get_transition_fields()`` to
choose which fields the user can edit. Django admin requires both
``has_change_permission(request, obj)`` and the transition's permission,
even for a button without editable fields.

.. code-block:: python

    from django.contrib import admin
    from django_fsm.admin import FlowAdminMixin
    from .models import Checkout

    @admin.register(Checkout)
    class CheckoutAdmin(FlowAdminMixin, admin.ModelAdmin):
        flow_state = Checkout.state

        def get_transition_fields(self, request, obj, slug):
            return ["note"] if slug == "reserve" else []

Both transition views load the object from the write database, even when
the button has no editable fields. Admin validates a durable transition's
form in the same transaction as the save. A custom ``clean()`` can use
``select_for_update()`` as in ``tests/checkout/admin.py``.
Before saving edits, both views request a row lock and compare the
stored ``StateData`` with the form instance. For a custom durable ``State``,
the getter must return the full record, including any active key.
If the edits invalidate a condition or the transition permission, the
view rolls them back and returns HTTP 403. Otherwise Django commits the edits,
then calls the transition synchronously via ``transaction.on_commit()``.
A rollback cancels the call. A timeout after the claim leaves the edits
and key in the database. An active claim blocks another submission.

For durable actions, admin calls ``save_model()`` only when the submitted
form has changes. An empty or unchanged form still runs the transition.
To record every successful approval, write the audit row in the model's
``@approve.commit`` hook. It runs in the completion transaction, including
when a worker completes the approval through recovery.
See ``tests/checkout/test_actions.py`` for both integrations.

Runnable Django examples
~~~~~~~~~~~~~~~~~~~~~~~~

From a checkout with Django installed, run any example below. Each folder
contains a model, a demo and tests. Start with ``tests/checkout/models.py``
and follow the imports to ``services.py``. The demos use temporary SQLite
databases for the application and the simulated services.

.. list-table::
   :header-rows: 1
   :widths: 44 56

   * - Command
     - What to watch
   * - ``python -m tests.checkout.demo``
     - A worker dies after payment. A later scan ships the order once.
   * - ``python -m tests.transfer.demo``
     - A lost credit reply needs verification. Only a confirmed rejection triggers a refund.
   * - ``python -m tests.webhooks.demo``
     - One receiver accepts a webhook before a crash. Other deliveries continue.
   * - ``python -m tests.order_validation.demo``
     - Independent checks finish while the fraud response is delayed.
   * - ``python -m tests.marketplace.demo``
     - Payouts use conditions, database guards and atomic related writes.

Two more examples run workers in separate processes. Each task takes a
primary key and reloads the row. Schedule the scan in ``tasks.py`` to pick
up lost work. It skips operations with an active key. The demos run the
scan explicitly so you can see when recovery starts.

- ``python -m tests.celery_worker.demo`` loses a shipping task after
  payment. Two scans schedule the same shipment. The warehouse receives
  one request. Install ``celery>=5.5,<6`` to run it.
- ``python -m tests.django_tasks.demo`` stops after the bank accepts a
  charge. A new worker skips the duplicate. The app looks up the receipt
  by key and reconciles the payment. Use Django 6.0 with
  ``django-tasks-db>=0.13,<0.14``.

Async transitions
-----------------

To publish a saved draft in one awaited call, replace ``BlogPost.publish()``
and its decorator with this async version.

.. code-block:: python

    @transition(field=state, source=Status.DRAFT, target=Status.PUBLISHED,
                conditions=[this.can_publish],
                permission='articles.change_blogpost')
    async def publish(self):
        await self.asave(update_fields=['state'])

On both Django models and plain Python classes, the transition starts
when you await it. Here it sets ``post.state`` to ``'published'`` in memory
before the method runs, so ``asave()`` writes the new state.

If a Django transition has async pre- or post-transition receivers and
you call it inside an event loop, define it with ``async def`` and await it.
This includes transitions called from another transition. A synchronous
call in this situation raises ``RuntimeError`` before sending signals or
running the transition body.

This helper checks the user's permission and the 300-character rule.

.. code-block:: python

    from django.core.exceptions import PermissionDenied
    from articles.models import BlogPost
    from django_fsm import ahas_transition_perm

    async def publish_post(pk, user):
        post = await BlogPost.objects.aget(pk=pk)
        if not await ahas_transition_perm(post.publish, user):
            raise PermissionDenied
        await post.publish()
        return post

Try it in an async view with a user who has the ``articles.change_blogpost``
permission. Start with a fresh draft.

.. code-block:: python

    draft = await BlogPost.objects.acreate(text='x' * 300)
    await publish_post(draft.pk, request.user)
    saved = await BlogPost.objects.aget(pk=draft.pk)
    assert saved.state == 'published'

See `Async transitions in depth <https://docs.viewflow.io/fsm/async.html>`_.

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

Django admin, Viewflow and REST
-------------------------------

The optional mixins run synchronous transitions on a separate flow class
that wraps a model instance. To expose a method like ``BlogPost.publish()``,
define the action on that class with ``@state.transition``. See the
`ReportFlow example <https://docs.viewflow.io/fsm/models.html#flow-class>`_.

Install ``django-viewflow`` to use these two mixins.

- ``FlowAdminMixin`` adds actions to the `Django admin <https://docs.viewflow.io/fsm/admin.html>`_.
- ``FlowViewsMixin`` shows actions and state charts in a
  `Viewflow viewset <https://docs.viewflow.io/fsm/viewset.html>`_.

For `Django REST Framework <https://docs.viewflow.io/fsm/rest.html>`_,
install ``django-fsm[rest]``. ``FlowRESTMixin`` adds endpoints to list and
run transitions without requiring Viewflow.

Upgrading from django-fsm 3.x
-----------------------------

For a fixed target, 3.x changed the state after the method returned.
Since 5.0, the state changes **before the method body runs**.
Code that reads ``self.state`` inside the method sees the target state.

If the method raises, django-fsm restores the source state in memory
unless you specify an ``on_error`` state. Database writes and external
side effects remain. For synchronous Django code, wrap the transition
and ``save()`` in ``transaction.atomic()`` when their database writes must
roll back together.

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
