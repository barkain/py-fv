from jobs.domain import Event, Job


def step(job: Job, event: Event) -> Job:
    if job.state == "done" or job.state == "failed":
        return job
    attempts = job.attempts

    if event.kind == "claim":
        if job.state == "running" and event.now < job.lease_until:
            return job
        if attempts >= 3:  # the last worker stopped without an answer
            return Job("failed", job.token, 0, attempts)
        return Job("running", job.token + 1, event.now + 60, attempts + 1)

    if job.state == "queued" or event.token != job.token:
        return job
    if event.kind == "complete":
        return Job("done", job.token, 0, attempts)
    if attempts < 3:
        return Job("queued", job.token, 0, attempts)
    return Job("failed", job.token, 0, attempts)
