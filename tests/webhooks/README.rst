Independent webhook deliveries
==============================

Read models.py for one delivery per event and destination. In demo.py the
billing receiver accepts a request just before the worker dies. A fresh
scan skips the completed warehouse delivery and the unresolved billing
request, then sends to CRM.

The demo verifies billing by key and reconciles without a resend. The tests
also show how retry works with a receiver that deduplicates by key. Four
requests produce only three deliveries.

The send transition calls post_webhook from services.py. That module also
provides the delivery lookup used after a lost response.

Run from the repository root with Django installed. Both the app and the
fake receiver use temporary SQLite databases. No network access is needed.

.. code-block:: console

    python -m tests.webhooks.demo
    python -m django test tests.webhooks --settings=tests.example_settings
