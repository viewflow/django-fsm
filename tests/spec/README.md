# Durable transitions in TLA+

[durable.tla](durable.tla) models one persistent `State` on one row.
Two workers can load different snapshots, crash at any step and restart.
Requests can reach the provider after their sender has crashed.

## Run TLC

From the repository root, use Java 21 and the
[TLA+ 1.8.0 tools jar](https://github.com/tlaplus/tlaplus/releases/download/v1.8.0/tla2tools.jar).
Set `TLA_JAR` to its absolute path. Run in a temporary directory to keep
TLC's state files and counterexample traces outside the checkout.

```sh
work=$(mktemp -d)
cp tests/spec/*.tla tests/spec/*.cfg "$work/"
cd "$work"
java -Xmx1g -jar "$TLA_JAR" -workers 2 -config dedup.cfg durable.tla
java -Xmx1g -jar "$TLA_JAR" -workers 2 -config no-dedup.cfg durable.tla
```

Both configurations allow two successive keys and one retry per key.
A return to `pending` lets the next operation start while an old worker
still holds a stale snapshot.

| Configuration | When the application permits a retry | Distinct states checked | Result |
| --- | --- | ---: | --- |
| `dedup.cfg` | The receiver deduplicates concurrent and late requests by key | 44,312 | Passed |
| `no-dedup.cfg` | No prior effect, worker able to send, or request in flight | 6,104 | Passed |

Run the negative control separately. **Expect a nonzero exit** and a trace
that violates `AtMostOneEffect`.

```sh
java -Xmx1g -jar "$TLA_JAR" -workers 2 -config unsafe.cfg durable.tla
```

Here a worker sends a charge and restarts. The provider has no record of
the request yet. The worker renews the claim and sends again. Both requests
reach the provider, which applies the charge twice under the same key.
The application must establish that a retry is safe before calling `retry`.

## Model and guarantees

- `Claim`, `Renew` and `Finish` assume an atomic conditional write comparing
  value, version and key. `FreshWrites` checks the writer's snapshot and
  version increment. `SingleClaim` and `ClosedKeysStayClosed` check the
  active identity against a history kept only by the model.
- `Send` and `Deliver` are separate steps. `ClaimBeforeCall` checks request
  versions against committed claims and limits sends to the number of
  claims and renewals. `AtMostOneEffect` counts successful effects per key.
- `ValidCompletion` checks the committed value against provider evidence.
  A fixed `charge` can recover a decline via `fail`, optionally nesting
  `close`. `decide` represents a verified dynamic target, including the
  source state. `remind` always returns to the source.
- `SentProgress` requires every sent operation to close eventually.
  It assumes eventual delivery with a stable, verifiable result, eventual
  reload by worker 1 and reconciliation if enabled infinitely often.
  A crash before sending can leave an unresolved claim open indefinitely.

TLC explores these finite configurations. The model assumes immutable
inputs, valid evidence and stable transition definitions. Python execution,
the database implementation of conditional writes and coordination across
independent state fields are outside its scope.
