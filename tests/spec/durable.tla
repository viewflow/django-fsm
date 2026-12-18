---------------------------- MODULE durable ----------------------------
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS Deduplicate, Fault, MaxKeys, MaxRetries, MaxLocal
ASSUME Fault \in {"none", "no-version", "in-flight", "live-sender", "no-evidence"}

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
    /\ ops' = Append(ops, [method |-> method, result |-> "", closed |-> FALSE,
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

\* A fixed charge that was declined needs recovery via fail(). That local
\* alternative may also nest close() before the single completion write.
Targets(s, result, recovery) ==
    IF s.transition = "charge" /\ result = "failed"
    THEN IF recovery THEN {"failed", "closed"} ELSE {}
    ELSE {result}

Finish(w, k, recovery) ==
    LET s == workers[w].snapshot IN
    /\ IF recovery THEN workers[w].phase = "loaded"
                   ELSE workers[w].phase = "waiting" /\ s \notin requests
    /\ k # 0 /\ k = s.key
    /\ Matches(s)
    /\ IF ops[k].result # ""
       THEN \E target \in Targets(s, ops[k].result, recovery) :
                row' = IdleRow(target, s.version + 1)
       ELSE \* Mistake a missing response for a definitive decline.
            /\ Fault = "no-evidence" /\ recovery
            /\ s.transition = "charge" /\ InFlight(k)
            /\ row' = IdleRow("failed", s.version + 1)
    /\ ops' = [ops EXCEPT ![k].closed = TRUE]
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
    /\ {k \in DOMAIN ops : ~ops[k].closed} = (IF row.key = 0 THEN {} ELSE {row.key})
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

ClosedKeysStayClosed == [][\A k \in DOMAIN ops : ops[k].closed =>
    /\ ops'[k].closed
    /\ ops'[k].versions = ops[k].versions
    /\ row'.key # k
    ]_vars

ValidCompletion == [][
    /\ (row.key = 0 /\ row'.key = 0 /\ row' # row) =>
        /\ <<row.value, row'.value>> \in {<<"pending", "cancelled">>, <<"cancelled", "pending">>}
        /\ UNCHANGED <<ops, requests>>
    /\ row'.key # 0 => row'.value = row.value
    /\ (row.key # 0 /\ row'.key = 0) =>
        LET result == ops[row.key].result IN
        /\ result \in Outcomes(row.transition)
        /\ \/ row'.value = result
           \/ row.transition = "charge" /\ result = "failed" /\ row'.value = "closed"
    ]_vars

\* Delivery eventually yields verifiable evidence in this model. A crash
\* before sending can leave a claim open for manual review indefinitely.
SentProgress ==
    \A k \in 1..MaxKeys :
        (k \in DOMAIN ops /\ ops[k].sends > 0) ~> (k \in DOMAIN ops /\ ops[k].closed)
========================================================================
