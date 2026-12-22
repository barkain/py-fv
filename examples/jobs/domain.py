from dataclasses import dataclass
from typing import Annotated, Literal

from annotated_types import Ge, Le

type Nat = Annotated[int, Ge(0)]
type Attempts = Annotated[int, Ge(0), Le(3)]


@dataclass(frozen=True, slots=True)
class Job:
    state: Literal["queued", "running", "done", "failed"]
    token: Nat  # grows with each claim, so an old worker has an old token
    lease_until: Nat
    attempts: Attempts

    def __post_init__(self) -> None:
        assert self.state != "queued" or self.attempts < 3
        assert self.state != "running" or self.attempts >= 1


@dataclass(frozen=True, slots=True)
class Event:
    kind: Literal["claim", "complete", "fail"]
    token: Nat  # the token of the worker, not used for a claim
    now: Nat  # the time of the database, in seconds
