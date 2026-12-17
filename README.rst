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
move to the next state. With ``states=None``, you can use strings directly.

.. code-block:: python

    from django_fsm import State

    class Post:
        state = State(states=None, default='draft')

        @state.transition(source='draft', target='published')
        def publish(self):
            pass

    post = Post()
    post.publish()
    assert post.state == 'published'

The decorator handles the state change, so the method body can be empty.
Call ``post.publish()`` again and you'll get ``NoTransition``
because the post is already published.

Recovering after a crash
------------------------

A provider can accept a payment just before your worker stops. To recover,
save the pending payment and its amount before scheduling work. Give each
external operation its own synchronous transition. The first read of
``self.charge.key`` calls your persistence hook before the provider receives
the request.

.. code-block:: python

    from django_fsm import PendingWrite, State, StateData

    class Payment:
        state = State(None, default='pending')

        def __init__(self, store, pk, amount, record, receipt=None):
            self.store, self.pk = store, pk
            self.amount, self.record, self.receipt = amount, record, receipt

        @state.getter()
        def read(self):
            return self.record

        @state.setter()
        def write(self, record):
            self.record = record

        @state.persist()
        def save(self, write: PendingWrite):
            self.store.save(self, write)

        @state.transition(source='pending', target='paid')
        def charge(self, provider):
            self.receipt = provider(self.charge.key, self.amount)

Initialize a new row with ``StateData('pending')``. Implement ``store.save``
as a conditional update. Match the row ID, immutable amount and the
``value``, ``version`` and ``key`` in ``write.previous``. Raise on conflict.
Save ``self.record`` on every write. **Use self.record.value for the database
state column.** During a claim, ``self.state`` can already be ``'paid'`` in the
calling thread while the durable value is still ``'pending'``. Other threads
see the last committed state. Commit the claim before returning the key.
Write the receipt only when ``write.phase == 'complete'`` and
``write.transition == 'charge'``, together with the successful final state.

In Django, start the worker in autocommit mode outside request transactions.
Use ``transaction.atomic(durable=True)`` inside each persistence callback.
An enclosing transaction can roll back the claim after the provider receives
the request. The built-in Admin, REST and Viewflow actions hide and reject
persistent transitions. Have the application schedule work after commit.

Scan pending rows with no active key and no review flag. Call
``payment.charge(provider)`` for each fresh row. A claimed row may belong to a
live worker. A competing retry can advance the version and invalidate that
worker's completion. Run recovery separately after establishing ownership,
for example after the original process exits. Expiry of a worker lease
alone says nothing about the provider's outcome.

Reload the row and read ``key = payment.record.key``. With an active key a
direct call raises ``RecoveryRequired``. Choose a recovery action based on
the receiver's evidence.

- Call ``payment.charge.retry(key, provider)`` only if the receiver still
  deduplicates that key or you have proved no attempt succeeded or can still
  succeed. A timeout alone leaves the outcome unknown.
- If the provider confirms the payment, verify the reference, amount, currency
  and recipient. Assign ``payment.receipt`` and call
  ``payment.charge.reconcile(key)``. This commits a fixed target without
  running the body or rechecking admission conditions.
- For a definitive decline, declare a local transition on the same state
  from ``pending`` to ``failed``, then call
  ``payment.charge.reconcile(key, via=payment.fail)``. Its conditions and
  method run before a single write records the failure and clears the claim.
  The method must take no additional arguments and perform no external work.
  It may call nested local transitions. They commit together and cannot
  claim another key or reenter the interrupted operation.
  The save hook receives ``write.transition == 'fail'``. Only save a new
  receipt on successful payment.
- If ``charge`` uses ``target=State.RETURN_VALUE('paid', 'failed')``, pass
  the verified outcome directly, for example
  ``payment.charge.reconcile(key, 'failed')``. The usual target validation
  applies. For ``State.GET_STATE``, also pass the verified target. The
  resolver is skipped and the declared ``states`` are checked. A fixed
  target cannot be overridden this way.
- If the outcome is unclear, call ``payment.charge.defer(key)``. Save the
  ``review`` write so an operator can investigate before another attempt.

For a confirmed reminder declared as ``awaiting`` to ``awaiting`` or with
no target, ``invoice.remind.reconcile(key)`` closes the operation and
leaves the invoice awaiting payment. Save a field such as the next reminder
date in the same write so the worker can distinguish the next delivery.

An outcome selected through ``via``, ``RETURN_VALUE`` or ``GET_STATE`` must
leave the original state. Use ``defer(key)`` for an uncertain outcome.
A conflicting outcome for a completed key
raises ``RecoveryConflict``. Store ``completed_via`` with the rest of
``StateData`` so a repeated decline can be recognized even if a nested
transition changed the final state.

A retry of a directly completed key returns ``None`` without calling the
provider. This includes dynamic outcomes such as ``'failed'``. Reload the
payment and check its state and receipt before shipping. If a local
alternative closed the key through ``via``, retry raises ``RecoveryConflict``.
Repeating the same reconciliation still returns ``None`` without saving.

The next claim or successful local transition clears the previous completion.
A late recovery job for that key raises ``RecoveryConflict``. Keep a separate
operation history if you need longer replay protection. Catch
``RecoveryRequired`` and ``RecoveryConflict`` before their base class
``TransitionNotAllowed`` so workers can flag incidents for review.

Use separate method names for fixed and dynamic targets. If one
method declares both, completed reconciliation raises ``RecoveryConflict``
because the original source is no longer stored. Local assignments remain in memory. Reload the row to read the saved
receipt, and discard stale instances after errors.

Transition names identify saved operations. Before renaming or removing a
method, stop new claims and resolve open ones, including deferred rows.
Register ``@state.persist()`` once per shared ``State``. A subclass override
does not replace the registered function. Registering again affects all
classes sharing that state. For subclass-specific storage, have the hook
call an ordinary overridable method on ``self``.

Run ``PYTHONPATH=. python -S examples/payment_recovery.py`` to see how a
confirmed decline survives a crash and a second worker scan.
Run ``PYTHONPATH=. python -S examples/payment_flow.py`` from the checkout to
see a worker resume after a crash. See the `SQLite store <examples/durable_payment.py>`_,
`recovery decisions <examples/payment_recovery.py>`_,
`payment and notification flow <examples/payment_flow.py>`_ and
`Django marketplace <examples/marketplace/models.py>`_ for complete examples.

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
        state = FSMField(default='draft', protected=True)
        text = models.TextField()

        @transition(field=state, source='draft', target='published',
                    conditions=[this.can_publish])
        def publish(self):
            pass

        @transition(field=state, source='published', target='hidden',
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
    assert BlogPost.objects.get(pk=post.pk).state == 'published'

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

    @transition(field=state, source='draft', target='published',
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
