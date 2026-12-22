Marketplace payouts and transactional outbox
============================================

Run from the repository root with Django installed. The shop, bank and
notification service use separate temporary SQLite databases. The demo
needs no broker, network access or credentials.

.. code-block:: console

    python -m tests.marketplace.demo
    python -m unittest -v tests.marketplace.test_sqlite

The order worker dies after the third seller receives a transfer. A new
worker pays the other sellers and verifies the interrupted transfer with
the bank. By then the order has advanced from paid to settled. Both
notifications are still waiting. The relay dies after the receiver accepts
the first one. On restart it sends the same event again and then sends the
settlement. The receiver records three attempts and two notifications.

Writing events
--------------

In models.py, the capture commit hook validates the bank reference and
inserts an OrderPaid event. It reads the updated state, version and charge
reference on the order's write database inside the transaction. At this
point the instance still holds the previous version. An insert failure
rolls back the completion and leaves the earlier claim open for recovery.
Claims and renewals produce no event.

A verified decline uses ``capture.reconcile(key, via=order.fail)`` and
records OrderFailed. An unknown outcome leaves the key open. The order
creates one payout per seller in the prepare_payouts commit hook and
records OrderSettled when every transfer matches the authorized allocation.

Each event stores a snapshot with its own UUID, payload schema version
and unique (order, order version, event type) tuple. Delivery changes
only the event's workflow columns. Keep the original payload format for
each schema version until those events have drained. The example rejects
message edits through model saves and queryset updates. Restrict direct
database writes and bulk imports separately.

Delivery and recovery
---------------------

Run ``relay(inbox)`` periodically on the write database. A post-commit
wakeup can reduce latency. A scan still finds the event if that wakeup
is lost. Each pass selects the first pending version per order before
applying its batch limit. A ``~Exists`` guard repeats the check when
claiming and completing delivery. An earlier pending event blocks its
order even while a sender holds its key. Different orders can progress.
Never advance a global cursor by row ID. Inserts on different orders
can commit in the opposite order.

After stopping previous senders, call ``relay(inbox, restart=True)``.
It first retries interrupted deliveries with their stored keys, then
scans for new work with ``ready()``. A timeout leaves the key open for
the next recovery pass. If a receipt is available, ``event.verify(inbox)``
can reconcile the exact message without resending. A confirmed permanent
rejection ends in ``rejected`` through ``reconcile(via=event.reject)``
and lets later events proceed. Retention can remove delivered rows.

Delivery is at least once. The remote effect and local acknowledgement
commit independently. In inbox.py the receiver inserts the event UUID
into processed_event in the same transaction as its notification.
A duplicate receives the stored decision. Reusing an ID with a different
payload raises an error. Keep receipts for the entire redelivery window.

PostgreSQL tests
----------------

Use a test server where the user can create databases. Set ``PGHOST``,
``PGPORT``, ``PGUSER`` and ``PGPASSWORD`` as needed.

.. code-block:: console

    python -m pip install -e '.[test]' 'psycopg[binary]>=3.2'
    python -m django test tests.marketplace.test_outbox_postgres --settings=tests.marketplace.postgres_settings

Set ``DJANGO_FSM_STATEFUL_EXAMPLES=1000`` for a longer run of the
two-connection relay schedules.
