# Durable transitions in TLA+

[durable.tla](durable.tla) models one durable `State` on one row.
Two workers can load different snapshots, crash at any step and restart.
Requests can reach the provider after their sender has crashed.
The model assumes atomic conditional writes. Separate Django tests check
the [generated SQL](../marketplace/test_sqlite.py) and
[competing claims on PostgreSQL](../marketplace/test_postgres.py).

## Run TLC

Use Java 21 and the
[TLA+ tools build 2026.12.24.010009](https://github.com/viewflow/django-fsm/releases/download/ci-tla2tools-2026.12.24.010009/tla2tools.jar)
(SHA-256 `146093074e502bcb04763af8c32bb70d29f7ce7bc1a0f1107b139725385dcf89`).
We mirror the JAR from [upstream revision 8650790](https://github.com/tlaplus/tlaplus/commit/865079098ff49444e6e0b814adf9f88699db9d61)
because upstream replaces the file under the `v1.8.0` tag.
Run the check from the repository root.

```sh
tests/spec/check.sh /path/to/tla2tools.jar
```

The script works in a temporary directory, so TLC's state files and traces
stay outside the checkout. It checks both configurations below and expects
each negative control to find its counterexample. CI runs it on every push.

Both configurations allow two successive keys, one retry per key and
two local writes. The local transitions cancel and reopen a pending order
without claiming a key. The row can return to `pending` while another
worker still holds the original snapshot.

| Configuration | When the application permits a retry | Distinct states checked | Result |
| --- | --- | ---: | --- |
| `dedup.cfg` | The receiver deduplicates concurrent and late requests by key | 256,400 | Passed |
| `no-dedup.cfg` | The application rules out a prior effect, a live sender and a request in flight | 35,480 | Passed |

## Negative controls

Each configuration relaxes one assumption. The script uses one TLC worker
for each negative control to make the first reported violation reproducible.
The model still has two application workers.

| Configuration | What goes wrong | Expected violation |
| --- | --- | --- |
| `unsafe.cfg` | The sender restarts and retries while the original request is still in flight. Both requests take effect. | `AtMostOneEffect` |
| `live-sender.cfg` | A worker pauses after claiming the key. A second worker renews it. Both workers then send. | `AtMostOneEffect` |
| `unsafe-reconcile.cfg` | Recovery records a decline while the charge is in flight. TLC flags the write before the provider receives the request. | `ValidCompletion` |
| `no-via.cfg` | A declined `charge` writes `failed` itself, bypassing `reconcile(key, via=fail)`. | `ValidCompletion` |
| `nocas.cfg` | One worker cancels and reopens the order. Without the version check, another worker claims it using the old snapshot. | `FreshWrites` |

## Model and guarantees

- `Local`, `Claim`, `Renew` and `Finish` assume an atomic conditional write comparing
  value, version and key. `FreshWrites` checks the writer's snapshot and
  version increment. `SingleClaim` and `ClosedKeysStayClosed` check the
  active identity against a history kept only by the model.
- `Claim` and `Renew` model the first read of the bound transition's
  `.key` in each attempt. The model assumes the body uses that key for
  every external call. Reading a cached key directly bypasses this step.
- `Send` and `Deliver` are separate steps. `ClaimBeforeCall` checks request
  versions against committed claims and limits sends to the number of
  claims and renewals. `AtMostOneEffect` counts successful effects per key.
- `ValidCompletion` checks local edges, provider evidence and which method
  closed the claim. A fixed `charge` can only commit `paid`. A confirmed
  decline requires recovery via `fail`, which may nest `close`.
  A declared recovery target can be the source state
  ([#308 AC26](https://github.com/viewflow/django-fsm/issues/308)).
  For example, `decide` can resolve to `pending`, and `remind` can stay
  in `pending` either directly or via `snooze`. Each path clears the key
  and advances the version.
- `SentProgress` requires every sent operation to close eventually.
  It assumes eventual delivery with a stable, verifiable result, eventual
  reload by worker 1 and reconciliation if enabled infinitely often.
  The model bounds retries. It gives no progress guarantee for unbounded
  competing retries in Python, where each renewal can invalidate another
  worker's completion. Coordinate recovery ownership in the application.
  A crash before sending can leave an unresolved claim open indefinitely.

TLC explores these finite configurations. The model assumes immutable
inputs, valid evidence and stable transition definitions.

## Replay Python executions

With the same Java setup and Hypothesis installed, run these checks from
the repository root.

```sh
DJANGO_FSM_STATEFUL_EXAMPLES=5000 python -m unittest tests.durable.test_threaded
python -m tests.spec.trace.check /path/to/tla2tools.jar
```

The first command runs two Python threads with separate instances, a shared
in-memory store and a receiver that deduplicates by key. Hypothesis schedules
the threads at conditional writes, sends and replies. Delivery is a separate
step. A simulated crash discards the thread and instance while the receiver
keeps any request in flight. Each run allows two keys, one retry per key
and two crashes.

The second command generates up to 100 schedules for TLC. The recorder maps
UUIDs to claim order and records the method passed to the setter on successful
completion as `closedBy`. It collapses steps that leave the abstract state
unchanged. [TraceSpec](trace/TraceSpec.tla) requires each observed change
to satisfy `Next` in `durable.tla`. A deadlock at position `pos` means the
next observation cannot follow it. Two deliberately altered traces check
that TLC rejects a send without a claim and a payment recorded without a
charge.

The Python workers omit `via=snooze` and the nested `close()` inside `fail()`,
so replay skips both paths. [Recovery tests](../durable/test_recovery_targets.py)
exercise them separately.

Replay checks safety on finite paths. It cannot establish eventual progress
or cover every thread interleaving. Database isolation and coordination
across independent state fields remain outside these checks.
