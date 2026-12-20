Checkout after a lost dispatch job
==================================

Read models.py for the reserve, pay and dispatch transitions. In demo.py
the worker exits immediately after committing the payment, before it can
schedule shipping. The next worker scans paid orders twice. The receipt
survives and the receiver records one payment and one shipment.

The tests also cover releasing a reservation after a confirmed decline.
A timeout alone leaves the reservation in place.

Call order.pay() to charge the card. The transition imports charge_card
from services.py, where the example sends the order ID and operation key.

Editing an order in Django admin
--------------------------------

With ``admin.site.register(Checkout)``, staff can correct the note even if
payment finished while the form was open. The reservation and receipt
belong to the worker, so the model declares both with ``editable=False``.

If a workflow change requires a fresh review, use
``admin.site.register(Checkout, form=VersionCheckedForm)`` instead.
The form in admin.py remembers the version from GET. On POST it checks
that version and locks the matching row until the admin saves the edit.
PostgreSQL supports this lock. SQLite only checks the version at validation
time. Two edits to the note alone do not advance the workflow version.

Running the example
-------------------

Run from the repository root with Django installed. Both the app and the
fake receiver use temporary SQLite databases. No network access is needed.

.. code-block:: console

    python -m tests.checkout.demo
    python -m django test tests.checkout --settings=tests.example_settings
