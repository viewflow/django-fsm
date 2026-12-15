django-fsm
==========

Django-friendly finite state machine support.

``django-fsm`` adds simple, declarative state management for Django models
and plain Python objects.

Define states and transitions on the class. Your views can then call
methods like ``post.publish()`` instead of assigning a new state directly.
Each transition checks the source state and business conditions before
running the method. Your view can check user permissions separately
with ``has_transition_perm()`` or delegate authorization to a UI or REST
`integration <Viewflow and Django REST Framework integrations_>`_.


Installation
------------

.. code-block:: console

    python -m pip install django-fsm

Plain Python classes need no other dependencies. See
`Plain Python State Machines`_ for an example.

Django models require Django 5.2 or later. To install Django along with
``django-fsm``, use:

.. code-block:: console

    python -m pip install 'django-fsm[django]'


Quick start
-----------

Add an ``FSMField`` to your Django model and mark transition methods with
the ``@transition`` decorator:

.. code-block:: python

    from django.db import models
    from django_fsm import FSMField, transition

    class BlogPost(models.Model):
        state = FSMField(default='draft', protected=True)

        @transition(field=state, source='draft', target='published')
        def publish(self):
            pass

The ``protected=True`` option prevents direct state modification:

.. code-block:: python

    post = BlogPost()
    post.state = 'published'  # Raises AttributeError

Calling ``post.publish()`` sets ``post.state`` to ``'published'`` in memory
before the method body runs. If the method raises an exception, the
transition restores ``'draft'`` in memory but leaves any database writes
intact. After a successful transition, call ``save()`` to persist the new state.

Create and apply migrations for the model. Then try this in the Django
shell, assuming your app is called ``blog``:

.. code-block:: python

    from blog.models import BlogPost
    from django_fsm import can_proceed

    post = BlogPost.objects.create()
    post.publish()
    post.save()
    assert post.state == 'published'

Calling ``post.publish()`` again raises ``TransitionNotAllowed`` because the
post is no longer a draft. ``can_proceed()`` checks the source state and
conditions without running the transition:

.. code-block:: python

    assert not can_proceed(post.publish)

``has_transition_perm()`` also checks the user's permission (see `Permissions`_).

If the method writes to the database, wrap the transition and ``save()``
in ``transaction.atomic()`` so those writes can roll back together.
To notify users only after a successful commit, register the notification
with ``transaction.on_commit()`` inside the same block.

In this alternative definition of ``BlogPost``, publishing requires at
least 300 characters of text. To try it, use a fresh Django app. Define
the model below, then create and apply its migrations.

Use the ``this`` helper to group transitions at the top of the class and
define their rules below. When the transition checks the condition, it resolves
``this.can_publish`` to the method on the post:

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

Calling ``post.hide()`` directly skips the permission check. In your view,
use ``has_transition_perm()`` to pass the current user to ``can_hide()``.
Only staff members can hide a published post through this view:

.. code-block:: python

    from django.core.exceptions import PermissionDenied
    from django_fsm import has_transition_perm

    if not has_transition_perm(post.hide, request.user):
        raise PermissionDenied

    post.hide()
    post.save()


Async transitions
-----------------

Use the same decorator on an ``async def`` method, either with a Django
field or with standalone ``State.transition``. Calling the method creates a
coroutine. Validation, signals and state changes start when you await it.

.. code-block:: python

    from django.core.exceptions import PermissionDenied
    from django.db import models
    from django_fsm import FSMField, ahas_transition_perm, transition

    class Order(models.Model):
        state = FSMField(default="new", protected=True)

        @transition(field=state, source="new", target="paid",
                    permission="shop.change_order")
        async def pay(self, gateway):
            receipt = await gateway.charge(
                self.pk, idempotency_key=f"pay-{self.pk}"
            )
            await self.asave(update_fields=["state"])
            return receipt

    async def pay_order(pk, user, gateway):
        order = await Order.objects.aget(pk=pk)
        if not await ahas_transition_perm(order.pay, user):
            raise PermissionDenied
        return await order.pay(gateway)

Load the state field eagerly. Accessing a deferred field can trigger a
synchronous query. State getters and setters must stay synchronous.
Transitions never save automatically. A fixed target or a validated
``GET_STATE`` result is visible inside the method, so you can save there.
With ``RETURN_VALUE``, save after awaiting the transition.

Use ``await acan_proceed(order.pay)`` to check the source and conditions,
or pass ``check_conditions=False`` for the source alone. Permissions remain
an explicit check. Conditions, permission callbacks, ``GET_STATE`` and
``on_success`` can be synchronous or asynchronous. Synchronous callbacks
run inline, so avoid blocking I/O. Sync checks and listings raise
``TypeError`` for awaitable predicates. Admin, REST and Viewflow transition
views only support synchronous actions.

Django waits for pre-transition receivers before resolving the target.
After pre succeeds, an exception through the success hook restores the
source or applies the configured ``on_error`` state. Cancellation before
commit restores the source and proxy class and skips ``on_error``.
Success post-transition receivers see the committed state. If a receiver
fails or is cancelled at that point, the target remains in place.

Rollback only affects the in-memory state and proxy class. It cannot undo
a database write or an external charge. Use an idempotency key for retries.
While a transition is running, another asyncio task trying a transition
on the same instance and field gets ``RuntimeError``. Nested calls in the
same task are allowed. Separate instances of the same row are independent.


Conditions and Permissions
--------------------------

Conditions
~~~~~~~~~~

Each entry in ``conditions`` can be a callable or a reference to a model
method such as ``this.can_publish`` (see `Quick start`_). A standalone
callable receives the model instance. Both forms must return a boolean.

All conditions must pass. If any returns ``False``, calling the transition
raises ``TransitionNotAllowed`` without running the method or changing the
state.

.. code-block:: python

    from django.db import models
    from django_fsm import FSMField, transition

    def can_publish(instance):
        return bool(instance.title and instance.body)

    class BlogPost(models.Model):
        state = FSMField(default='draft')
        title = models.CharField(max_length=200)
        body = models.TextField()

        @transition(field=state, source='draft', target='published',
                    conditions=[can_publish])
        def publish(self):
            pass

Permissions
~~~~~~~~~~~

The ``permission`` argument can name a Django permission. In this example,
the ``blog`` app defines a custom permission in ``Meta.permissions``:

.. code-block:: python

    from django.db import models
    from django_fsm import FSMField, transition

    class BlogPost(models.Model):
        state = FSMField(default='draft')

        class Meta:
            permissions = [('can_publish', 'Can publish blog posts')]

        @transition(field=state, source='draft', target='published',
                    permission='blog.can_publish')
        def publish(self):
            pass

Create and apply the migration, then grant ``blog.can_publish`` to users
or groups that should be able to publish.

A direct call such as ``post.publish()`` does not check user permissions.
Your view or integration must authorize the user before running the
transition. ``has_transition_perm()`` checks the source state, conditions
and user permission together:

.. code-block:: python

    from django.core.exceptions import PermissionDenied
    from django_fsm import has_transition_perm

    if not has_transition_perm(post.publish, request.user):
        raise PermissionDenied

    post.publish()
    post.save()


Dynamic Targets
---------------

Use ``RETURN_VALUE(*allowed_states)`` when the method returns the target
state. Here the task stays pending until ``review()`` returns:

.. code-block:: python

    from django.db import models
    from django_fsm import FSMField, RETURN_VALUE, transition

    class Task(models.Model):
        status = FSMField(default='pending')

        @transition(field=status, source='pending',
                    target=RETURN_VALUE('approved', 'rejected'))
        def review(self, score):
            return 'approved' if score >= 80 else 'rejected'

Use ``GET_STATE`` when the method needs to see the new state as it runs.
The callback receives the instance and the arguments passed to the method.
Here it selects the target before ``review()`` starts:

.. code-block:: python

    from django.db import models
    from django_fsm import FSMField, GET_STATE, transition

    def review_target(task, score):
        return 'approved' if score >= 80 else 'rejected'

    class Task(models.Model):
        status = FSMField(default='pending')

        @transition(field=status, source='pending',
                    target=GET_STATE(review_target, states=['approved', 'rejected']))
        def review(self, score):
            return self.status

    assert Task().review(85) == 'approved'

In both examples, an unlisted target raises ``InvalidTargetState`` and
the task stays pending. ``GET_STATE`` rejects the target before ``review()``
runs. ``RETURN_VALUE`` can only detect the error after ``review()`` returns.


Plain Python State Machines
---------------------------

Use ``State`` for plain Python classes without Django models or settings.
Pass ``states=None`` to use string values directly. The transition below
defines the allowed move from ``'draft'`` to ``'published'``:

.. code-block:: python

    from django_fsm import State

    class Review:
        state = State(states=None, default='draft')

        @state.transition(source='draft', target='published')
        def publish(self):
            pass

    review = Review()
    review.publish()
    assert review.state == 'published'


Upgrading from django-fsm 3.x
-----------------------------

Version 5.0 uses the Viewflow transition engine. For a fixed target,
django-fsm 3.x applied the new state after the method returned.
Version 5.0 applies it **before the method body runs**. Code that reads
``self.state`` inside the method therefore sees the target state.

``GET_STATE`` also computes and applies its target before the method runs.
``RETURN_VALUE`` applies the target after the method returns.

If the method raises, the adapter restores the source state in memory
by default. If you specify ``on_error``, the adapter applies that state
instead. Neither action undoes database writes or
external side effects performed by the method. Use ``transaction.atomic()``
around the transition and ``save()`` when those database writes must roll
back together.


Viewflow and Django REST Framework integrations
-----------------------------------------------

All three mixins check the current user's permission before running a
transition. Declare ``permission`` on each transition you want to restrict.

These mixins expect a flow class that takes the model instance as its
constructor argument. For example, if ``PostFlow`` wraps a ``BlogPost`` and
defines a ``State`` attribute named ``state``, set ``flow_state = PostFlow.state``
on the admin or viewset.

With ``django-viewflow`` installed, you can add transitions to the Django
admin or a Viewflow viewset:

- ``django_fsm.admin.FlowAdminMixin`` adds transition actions to the
  Django admin change form.
- ``django_fsm.viewset.FlowViewsMixin`` shows available transitions on
  the detail page and adds a state chart to the list page.

For Django REST Framework, install ``django-fsm[rest]``.
``django_fsm.rest.FlowRESTMixin`` adds endpoints to list and run transitions
on a viewset. This mixin works without Viewflow or Viewflow Pro.


Documentation & Contributing
----------------------------

- Full documentation: https://docs.viewflow.io/fsm/index.html
- Contributing & development instructions: see `CONTRIBUTING.rst <https://github.com/viewflow/django-fsm/blob/master/CONTRIBUTING.rst>`_


License
-------

Django FSM is licensed under AGPL-3.0-or-later with the viewflow-library-exception.
See ``LICENSE`` and ``LICENSE_EXCEPTION`` for details.
