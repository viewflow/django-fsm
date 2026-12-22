---------------------------- MODULE durable ----------------------------
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS Deduplicate, Fault, MaxKeys, MaxRetries, MaxLocal
ASSUME Fault \in {"none", "no-version", "in-flight", "live-sender", "no-evidence", "no-via"}

Workers == {1, 2}
Methods == {"charge", "decide", "remind"}
Outcomes(method) ==
    CASE method = "charge" -> {"paid", "failed"}
      [] method = "decide" -> {"paid", "failed", "pending"}
      [] method = "remind" -> {"pending"}

IdleRow(value, version) ==
    [value |-> value, version |-> version, key |-> 0, transition |-> ""]
Worker(phase, snapshot) == [phase |-> phase, snapshot |-> snapshot]
Idle == Worker("idle", IdleRow("pending", 0))

\* Keys index a bounded history. Only row is stored by the application.
\* ops tracks provider evidence and ghost counters for the invariants.
VARIABLES row, workers, requests, ops, localWrites
vars == <<row, workers, requests, ops, localWrites>>

Init ==
    /\ row = IdleRow("pending", 0)
    /\ workers = [w \in Workers |-> Idle]
    /\ requests = {}
    /\ ops = <<>>
    /\ localWrites = 0

Matches(s) ==
    /\ Fault # "no-version" => s.version = row.version
    /\ s.value = row.value
    /\ s.key = row.key

\* Restart may also discard local work and reload in one step.
Load(w) ==
    /\ workers[w] # Worker("loaded", row)
    /\ workers' = [workers EXCEPT ![w] = Worker("loaded", row)]
    /\ UNCHANGED <<row, requests, ops, localWrites>>

Crash(w) ==
    /\ workers[w] # Idle
    /\ workers' = [workers EXCEPT ![w] = Idle]
    /\ UNCHANGED <<row, requests, ops, localWrites>>

\* Cancel and reopen can return the row to pending with a newer version.
\* Bound local writes independently of the number of external operations.
Local(w) ==
    LET s == workers[w].snapshot IN
    /\ workers[w].phase = "loaded" /\ localWrites < MaxLocal
    /\ s.key = 0 /\ s.value \in {"pending", "cancelled"}
    /\ Matches(s)
    /\ row' = IdleRow(IF s.value = "pending" THEN "cancelled" ELSE "pending",
                      s.version + 1)
    /\ localWrites' = localWrites + 1
    /\ workers' = [workers EXCEPT ![w] = Idle]
    /\ UNCHANGED <<requests, ops>>

Claim(w, method) ==
    LET s == workers[w].snapshot IN
    /\ workers[w].phase = "loaded"
    /\ s.value = "pending" /\ s.key = 0 /\ Len(ops) < MaxKeys
    /\ Matches(s)
    /\ row' = [s EXCEPT !.version = @ + 1, !.key = Len(ops) + 1,
                        !.transition = method]
    /\ ops' = Append(ops, [method |-> method, result |-> "", closedBy |-> "",
                           versions |-> {row'.version}, sends |-> 0, effects |-> 0])
    /\ workers' = [workers EXCEPT ![w] = Worker("ready", row')]
    /\ UNCHANGED <<requests, localWrites>>

NoLiveSender(k) ==
    \A w \in Workers : workers[w].phase = "ready" => workers[w].snapshot.key # k

InFlight(k) == \E r \in requests : r.key = k

\* Without deduplication the application must rule out both a paused
\* sender and an earlier request still on its way to the provider.
MayRetry(k) ==
    \/ Deduplicate
    \/ /\ ops[k].result = ""
       /\ Fault = "live-sender" \/ NoLiveSender(k)
       /\ Fault = "in-flight" \/ ~InFlight(k)

Renew(w, k) ==
    LET s == workers[w].snapshot IN
    /\ workers[w].phase = "loaded" /\ k = s.key
    /\ Cardinality(ops[k].versions) < 1 + MaxRetries
    /\ MayRetry(k)
    /\ Matches(s)
    /\ row' = [s EXCEPT !.version = @ + 1]
    /\ ops' = [ops EXCEPT ![k].versions = @ \cup {row'.version}]
    /\ workers' = [workers EXCEPT ![w] = Worker("ready", row')]
    /\ UNCHANGED <<requests, localWrites>>

\* No new read before I/O. Another worker may already have advanced row.
Send(w) ==
    LET s == workers[w].snapshot IN
    /\ workers[w].phase = "ready"
    /\ requests' = requests \cup {s}
    /\ ops' = [ops EXCEPT ![s.key].sends = @ + 1]
    /\ workers' = [workers EXCEPT ![w].phase = "waiting"]
    /\ UNCHANGED <<row, localWrites>>

\* Each request carries its claim version, so two sends of one key can
\* be in flight together. Delivery survives a crash of the sender.
Deliver ==
    /\ \E r \in requests :
        LET k == r.key
            op == ops[k] IN
        /\ requests' = requests \ {r}
        /\ \E result \in Outcomes(r.transition) :
            /\ op.result = "" \/ result = op.result
            /\ ops' = [ops EXCEPT ![k].result = result,
                     ![k].effects = IF result = "failed" \/ (Deduplicate /\ op.result # "")
                                    THEN @ ELSE @ + 1]
    /\ UNCHANGED <<row, workers, localWrites>>

\* Remember the method passed to the setter, even when two methods can
\* commit the same value. Only the new row is part of the durable record.
CommitOutcome(s, method, target) ==
    /\ row' = IdleRow(target, s.version + 1)
    /\ ops' = [ops EXCEPT ![s.key].closedBy = method]

Finish(w, k, recovery) ==
    LET s == workers[w].snapshot IN
    /\ IF recovery THEN workers[w].phase = "loaded"
                   ELSE workers[w].phase = "waiting" /\ s \notin requests
    /\ k # 0 /\ k = s.key
    /\ Matches(s)
    /\ LET result == ops[k].result IN
       \/ /\ result # ""
          /\ s.transition = "charge" => result = "paid" \/ Fault = "no-via"
          /\ CommitOutcome(s, s.transition, result)
       \* Recovery via fail() may nest close() before the single write.
       \/ /\ recovery /\ s.transition = "charge"
          /\ \/ result = "failed"
             \/ Fault = "no-evidence" /\ result = "" /\ InFlight(k)
          /\ \E target \in {"failed", "closed"} : CommitOutcome(s, "fail", target)
       \/ /\ recovery /\ s.transition = "remind" /\ result = "pending"
          /\ CommitOutcome(s, "snooze", s.value)
    /\ workers' = [workers EXCEPT ![w] = Idle]
    /\ UNCHANGED <<requests, localWrites>>

\* An operator can supply any previously issued key, including a closed one.
Retry(w) == \E k \in DOMAIN ops : Renew(w, k)
Reconcile(w) == \E k \in DOMAIN ops : Finish(w, k, TRUE)

Next ==
    \/ Deliver
    \/ \E w \in Workers :
        \/ Load(w) \/ Crash(w) \/ Local(w) \/ Send(w) \/ Retry(w)
        \/ \E method \in Methods : Claim(w, method)
        \/ Finish(w, workers[w].snapshot.key, FALSE) \/ Reconcile(w)

\* For progress only, assume delivery and a recovery worker that eventually
\* reloads and takes an opportunity to reconcile despite repeated crashes.
Spec == Init /\ [][Next]_vars
        /\ WF_vars(Deliver) /\ WF_vars(Load(1)) /\ SF_vars(Reconcile(1))

SingleClaim ==
    /\ {k \in DOMAIN ops : ops[k].closedBy = ""} = (IF row.key = 0 THEN {} ELSE {row.key})
    /\ IF row.key = 0 THEN row.transition = ""
       ELSE row.value = "pending" /\ row.transition = ops[row.key].method

ClaimBeforeCall ==
    /\ \A r \in requests :
        /\ r.key \in DOMAIN ops /\ r.version <= row.version
        /\ r.version \in ops[r.key].versions
        /\ r.transition = ops[r.key].method
    /\ \A k \in DOMAIN ops : ops[k].sends <= Cardinality(ops[k].versions)

AtMostOneEffect == \A k \in DOMAIN ops : ops[k].effects <= 1

\* Check the writer's pre-state independently of the CAS guard.
FreshWrites == [][row' # row =>
    /\ row'.version = row.version + 1
    /\ \E w \in Workers : workers'[w] # workers[w] /\ workers[w].snapshot = row
    ]_vars

ClosedKeysStayClosed == [][\A k \in DOMAIN ops : ops[k].closedBy # "" =>
    /\ ops'[k].closedBy = ops[k].closedBy
    /\ ops'[k].versions = ops[k].versions
    /\ row'.key # k
    ]_vars

\* Check the worker that closed the key. Another worker may have loaded
\* the same row while the original caller was waiting for its response.
ValidVia(method, result) ==
    /\ \E w \in Workers : workers[w] = Worker("loaded", row) /\ workers'[w] = Idle
    /\ \/ /\ row.transition = "charge" /\ result = "failed"
          /\ method = "fail" /\ row'.value \in {"failed", "closed"}
       \/ /\ row.transition = "remind" /\ method = "snooze"
          /\ row'.value = row.value

ValidCompletion == [][
    /\ (row.key = 0 /\ row'.key = 0 /\ row' # row) =>
        /\ <<row.value, row'.value>> \in {<<"pending", "cancelled">>, <<"cancelled", "pending">>}
        /\ UNCHANGED <<ops, requests>>
    /\ row'.key # 0 => row'.value = row.value
    /\ (row.key # 0 /\ row'.key = 0) =>
        LET result == ops[row.key].result
            method == ops'[row.key].closedBy IN
        /\ result \in Outcomes(row.transition)
        /\ IF method = row.transition
           THEN /\ row'.value = result
                /\ method = "charge" => row'.value = "paid"
           ELSE ValidVia(method, result)
    ]_vars

\* Delivery eventually yields verifiable evidence in this model. A crash
\* before sending can leave a claim open for manual review indefinitely.
SentProgress ==
    \A k \in 1..MaxKeys :
        (k \in DOMAIN ops /\ ops[k].sends > 0) ~> (k \in DOMAIN ops /\ ops[k].closedBy # "")
========================================================================
