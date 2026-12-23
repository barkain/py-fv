from jobs.domain import Event, Job, Nat


def lease_ended(job: Job, now: Nat) -> bool:
    return job.state == "running" and now >= job.lease_until


def owns(job: Job, event: Event) -> bool:
    return job.state == "running" and event.token == job.token


def claim(job: Job, now: Nat) -> Job:
    if job.state != "queued" and not lease_ended(job, now):
        return job
    if job.attempts == 3:
        return Job("failed", job.token, 0, 3)
    return Job("running", job.token + 1, now + 60, job.attempts + 1)


def complete(job: Job) -> Job:
    return Job("done", job.token, 0, job.attempts)


def fail(job: Job) -> Job:
    return Job("queued" if job.attempts < 3 else "failed", job.token, 0, job.attempts)


def step(job: Job, event: Event) -> Job:
    if event.kind == "claim":
        return claim(job, event.now)
    if not owns(job, event):
        return job
    return complete(job) if event.kind == "complete" else fail(job)


def rules(new: Job, job: Job, event: Event) -> bool:
    claim_after_lease = event.kind == "claim" and lease_ended(job, event.now)
    return (
        new.token >= job.token
        and (job.state != "done" or new.state == "done")
        and (job.state != "failed" or new.state == "failed")
        and (new.state != "done" or job.state == "done" or event.token == job.token)
        and (not claim_after_lease or new.state == "failed" or new.token > job.token)
    )
