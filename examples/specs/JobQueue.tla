------------------------------ MODULE JobQueue ------------------------------
\* Several workers share one row of a database.
\*
\* py-fv generates the module JobQueuePython from the Python model:
\*   Step(job, event)  is  models.job.step
\*   ValidJob(value)   is  the type rules of jobs.domain.Job
\* So this file describes only the system around the state machine.
EXTENDS Integers, JobQueuePython

CONSTANTS Workers, UseLock
VARIABLES row, lock, now, worker

vars == <<row, lock, now, worker>>

Nobody == "nobody"
Idle == [phase |-> "idle"]
Final == {"done", "failed"}

Init ==
    /\ row = [state |-> "queued", token |-> 0, lease_until |-> 0, attempts |-> 0]
    /\ lock = Nobody
    /\ now = 0
    /\ worker = [w \in Workers |-> Idle]

\* Start a transaction: take the lock (SELECT ... FOR UPDATE) and read the row.
Begin(w, kind, token) ==
    /\ UseLock => lock = Nobody
    /\ lock' = IF UseLock THEN w ELSE lock
    /\ worker' = [worker EXCEPT ![w] =
         [phase |-> "transaction", copy |-> row,
          event |-> [kind |-> kind, token |-> token, now |-> now]]]
    /\ UNCHANGED <<row, now>>

Claim(w) == worker[w].phase = "idle" /\ Begin(w, "claim", 0)

Finish(w) ==
    /\ worker[w].phase = "working"
    /\ \E kind \in {"complete", "fail"} : Begin(w, kind, worker[w].token)

\* Write the new row and release the lock.
Commit(w) ==
    /\ worker[w].phase = "transaction"
    /\ LET old == worker[w].copy
           new == Step(old, worker[w].event)
           claimed == worker[w].event.kind = "claim" /\ new.token # old.token
       IN  /\ row' = new
           /\ worker' = [worker EXCEPT ![w] =
                IF claimed THEN [phase |-> "working", token |-> new.token] ELSE Idle]
    /\ lock' = IF UseLock THEN Nobody ELSE lock
    /\ UNCHANGED now

\* A worker can stop at any time. The database then cancels its transaction.
Crash(w) ==
    /\ worker[w] # Idle
    /\ worker' = [worker EXCEPT ![w] = Idle]
    /\ lock' = IF lock = w THEN Nobody ELSE lock
    /\ UNCHANGED <<row, now>>

\* Time is important only while a lease is open.
Tick ==
    /\ row.state = "running" /\ now < row.lease_until
    /\ now' = now + 30
    /\ UNCHANGED <<row, lock, worker>>

Next == Tick \/ \E w \in Workers : Claim(w) \/ Finish(w) \/ Commit(w) \/ Crash(w)

\* Time continues, idle workers ask for jobs, and each worker finishes or crashes.
Fairness ==
    /\ WF_vars(Tick)
    /\ \A w \in Workers :
         /\ WF_vars(Claim(w))
         /\ WF_vars(Finish(w) \/ Crash(w))
         /\ SF_vars(Commit(w))

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------
\* What must be true

RowIsValid == ValidJob(row)

OneOwner ==
    \A a, b \in Workers :
        (a # b /\ worker[a].phase = "working" /\ worker[b].phase = "working")
            => worker[a].token # worker[b].token

OwnerCompletes ==
    [][(row.state # "done" /\ row'.state = "done")
        => \E w \in Workers : worker[w].phase = "transaction"
                              /\ worker[w].event.token = row.token]_vars

FinalStays == [][row.state \in Final => row' = row]_vars

EveryJobEnds == <>(row.state \in Final)
=============================================================================
