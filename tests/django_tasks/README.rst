Django Tasks loses a payment reply
==================================

The application creates each payment with its final amount and makes all
later changes through transitions. Since the amount stays fixed, ``charge``
omits ``inputs`` and declares ``results=["receipt"]``. The field saves the
receipt and paid state together.

Read ``tasks.py`` for the task and the periodic scan. Both skip a payment
with an active key. The demo starts a ``db_worker`` process and stops it
after the bank accepts the charge, before Django saves the receipt.
A duplicate task finishes without sending another request.

After the worker exits, ``payment.confirm_charge()`` in ``models.py`` looks
up the receipt by key and amount, then calls ``reconcile()``. If the bank
cannot confirm the charge, the key stays active. The old queue entry still
says ``RUNNING``. Cleaning up abandoned tasks is a separate backend operation.

The demo uses Django 6.0 Tasks with the ``django-tasks-db`` backend and a
simulated bank in ``services.py``. Both use temporary SQLite databases.
Run from the repository root.

.. code-block:: console

    python -m pip install 'Django==6.0.*' 'django-tasks-db>=0.13,<0.14'
    python -m tests.django_tasks.demo
    python -m django test tests.django_tasks --settings=tests.django_tasks.settings
