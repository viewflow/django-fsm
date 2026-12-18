---------------------------- MODULE TraceSpec ----------------------------
EXTENDS durable, Json
VARIABLES run, pos

Runs == JsonDeserialize("runs.json")
AsSet(seq) == {seq[i] : i \in DOMAIN seq}
History(seq) == [i \in DOMAIN seq |-> [seq[i] EXCEPT !.versions = AsSet(@)]]

Start ==
    /\ run \in DOMAIN Runs
    /\ pos = 1
    /\ Init

\* Reject a bad starting snapshot instead of excluding that run from Start.
InitialSnapshot ==
    pos = 1 =>
        LET first == Runs[run][1] IN
        /\ row = first.row /\ workers = first.workers
        /\ requests = AsSet(first.requests) /\ ops = History(first.ops)

\* A deadlock before the final observation identifies an unexplained step.
Replay ==
    /\ UNCHANGED run
    /\ IF pos = Len(Runs[run])
       THEN UNCHANGED <<pos, vars>>
       ELSE LET obs == Runs[run][pos + 1] IN
            /\ pos' = pos + 1
            /\ row' = obs.row /\ workers' = obs.workers
            /\ requests' = AsSet(obs.requests) /\ ops' = History(obs.ops)
            /\ localWrites' = 0
            /\ Next
==========================================================================
