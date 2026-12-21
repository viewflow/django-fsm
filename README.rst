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
- **Supports sync and async transitions.** Use the same decorator for
  ``def`` and ``async def``. Run an `async transition <Async transitions_>`_
  with ``await``.
- **Supports recovery after a crash.** A
  `durable transition <Durable Django transitions_>`_ can record a key
  before a worker calls an external service.

Installation
------------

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
        def publish(self):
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
- ``lookup_charge`` returns a receipt only after verifying the original
  charge. See ``tests/django_tasks/services.py`` for a simulated bank.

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

Run ``makemigrations`` and ``migrate``. Django adds ``state_version``,
``state_key`` and ``state_transition`` alongside ``state``.

Call the synchronous transition on a saved instance in autocommit mode,
outside ``transaction.atomic()``.

.. code-block:: python

    payment = Payment.objects.create(amount=2500)
    payment.charge()
    assert payment.state == Payment.Status.PAID

Reading ``self.charge.key`` commits the key before the request. On success,
the transition saves the new state, writes the fields listed in ``results``
and clears the key in one transaction. No extra ``save()`` is needed.

By default a transition checks and writes only its own workflow columns.
Add ``inputs=["amount"]`` to the decorator to compare the stored amount
with its value at the start of this attempt. Your application decides when
users can edit business fields and keeps the request details stable between
attempts.

Finding work
~~~~~~~~~~~~

A worker can periodically scan the write database for pending payments
without an active key. If two workers pick the same payment, only one
can claim that version.

.. code-block:: python

    from django_fsm import ConcurrentTransition
    from .models import Payment

    def charge_pending():
        ready = Payment.state.ready(Payment.Status.PENDING)
        for payment in Payment.objects.filter(ready).iterator():
            try:
                payment.charge()
            except ConcurrentTransition:
                continue  # Discard this stale instance.

Recovering after a crash
~~~~~~~~~~~~~~~~~~~~~~~~

Look for unfinished requests with ``Payment.objects.filter(state_key__isnull=False)``.
Once the original worker has stopped, have one recovery worker reload the
payment. If the bank confirms the charge, use the receipt it returns.

.. code-block:: python

    from .services import lookup_charge

    payment = Payment.objects.get(
        pk=payment_id, state_transition="charge", state_key__isnull=False,
    )
    key = payment.state_key
    payment.receipt = lookup_charge(key, amount=payment.amount)
    payment.charge.reconcile(key)

``reconcile()`` saves the verified receipt and paid state without running
``charge()`` again. For other outcomes, choose one action.

- For a confirmed decline, call ``payment.charge.reconcile(key, via=payment.fail)``.
- To resend the same request while the bank still deduplicates the key,
  call ``payment.charge.retry(key)``.
- If the outcome is unknown, leave the key active and check again later.

Run ``python -m tests.checkout.demo`` from the repository root to see a
worker resume after a crash. The demo uses temporary databases and a
simulated service. The `marketplace example <tests/marketplace/models.py>`_
shows how to validate an order and record related payouts.
See `Durable Django transitions <https://docs.viewflow.io/fsm/durable.html>`__
for related writes, concurrent edits, recovery and worker examples.

Custom storage
~~~~~~~~~~~~~~

For plain Python or an existing storage schema, use ``State(..., durable=True)``.
Supply a getter that returns ``StateData`` and a setter that checks the
previous record and commits the new one in a single conditional write.
The same ``key``, ``retry()`` and ``reconcile()`` APIs apply.
See `Custom storage with State <https://docs.viewflow.io/fsm/persistence.html>`_.

Run ``python -S -m tests.durable.payment_recovery`` without Django.
The `SQLite store <tests/durable/durable_payment.py>`_,
`recovery decisions <tests/durable/payment_recovery.py>`_ and
`payment and notification flow <tests/durable/payment_flow.py>`_ show
how the parts fit together.

Django admin, Viewflow and REST
-------------------------------

With ``django-viewflow`` installed, point ``flow_state`` at a durable field.
For example, staff can reserve stock from the Django admin and enter a
note before the transition runs.

.. code-block:: python

    from django.contrib import admin
    from django_fsm.admin import FlowAdminMixin
    from .models import Checkout

    @admin.register(Checkout)
    class CheckoutAdmin(FlowAdminMixin, admin.ModelAdmin):
        flow_state = Checkout.state

        def get_transition_fields(self, request, obj, slug):
            return ["note"] if slug == "reserve" else []

The `checkout model <tests/checkout/models.py>`_ declares the transition
permission. Admin also requires permission to change the order. Django
commits the note before starting the transition.

For ordinary model fields, define actions on a
`separate flow class <https://docs.viewflow.io/fsm/models.html#flow-class>`_.
See `Django admin <https://docs.viewflow.io/fsm/admin.html>`_ for ``FlowAdminMixin``
and `Viewflow viewsets <https://docs.viewflow.io/fsm/viewset.html>`_ for
``FlowViewsMixin``.

For `Django REST Framework <https://docs.viewflow.io/fsm/rest.html>`_,
install ``django-fsm[rest]``. ``FlowRESTMixin`` lists and runs ordinary
synchronous transitions on a flow class.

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
