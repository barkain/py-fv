"""Choose the inputs for the generated tests, and make a failing input smaller.

First come the edges of each type, then random values from a seed. `docs/TESTS.md` describes this
profile. A change of the values that a seed gives needs a new `VERSION`.

Nothing here runs a function, and nothing depends on the project except the types of its model.
"""

import random
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import product
from math import prod

from pyfv.witness import Argument, Exact, Parameter, is_short, problem_with

VERSION = 1
BITS = 64  # the largest distance from an edge or from an earlier number, if the type has no end
LONGEST = 20  # characters of a text
# Everything that `str.strip` removes, and two characters that only look like a space.
SPACES = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\u200b\ufeff"
)
EDGES = ("", "a", " ", " a ", "\ta\n", "\u3000a\u3000", "\0", "\U0001f600", "a" * LONGEST)
SURROGATES = range(0xD800, 0xE000)  # parts of a character. Only a pair of them is a real text
PARTS = 64  # the search changes at least such a part of a text, so a long one needs little memory
NONE_RATE = 8  # one of so many random values is None, if the type permits it
STEP = 100  # the search for a smaller number becomes so many times more exact in each round

# The smallest and the largest values of a plan. A process can return only 10 MiB of results.
LIMITS = {
    "samples": (1, 50_000),
    "seed": (0, 2**64 - 1),
    "max_attempts": (1, 1_000_000),
    "seconds": (1, 3_600),
}

type Row = tuple[Argument, ...]


class GeneratorError(ValueError):
    """The types or the plan permit no complete run."""


@dataclass(frozen=True, slots=True)
class Plan:
    samples: int = 1_000  # different inputs, at least
    seed: int = 42
    max_attempts: int = 10_000  # random values, also the ones that nobody can use
    seconds: int = 30  # for the complete case, without the work after a failure

    def __post_init__(self) -> None:
        for name, (least, most) in LIMITS.items():
            value = getattr(self, name)
            if type(value) is not int or not least <= value <= most:
                reason = f"{name} must be a whole number from {least} to {most}"
                raise GeneratorError(reason)
        if self.max_attempts < self.samples:
            raise GeneratorError("max_attempts must not be smaller than samples")


@dataclass(frozen=True, slots=True)
class Sample:
    rows: tuple[Row, ...]  # all of them are different
    size: int | None = None  # of the complete domain, if this has an end
    edges: int = 0  # the rows that do not depend on the seed
    attempts: int = 0
    rejected: int = 0  # outside of the limits of a type
    duplicates: int = 0

    @property
    def has_all(self) -> bool:
        return len(self.rows) == self.size


def generate(parameters: Sequence[Parameter], plan: Plan) -> Sample:
    sizes = [size_of(parameter) for parameter in parameters]
    edges = [edges_of(parameter) for parameter in parameters]
    for parameter, values in zip(parameters, edges, strict=True):
        if not values:
            raise GeneratorError(f"no value is possible for {parameter.name}")
    known = [number for number in sizes if number is not None]
    size = prod(known) if len(known) == len(sizes) else None
    # Random values find the last ones of a small domain only after many attempts.
    if size is not None and size <= 2 * plan.samples:
        rows = tuple(row_of(parameters, each) for each in product(*map(values_of, parameters)))
        return Sample(rows, size, edges=size)

    start = [values[0] for values in edges]
    found = dict.fromkeys(
        row_of(parameters, [*start[:place], value, *start[place + 1 :]])
        for place, values in enumerate(edges)
        for value in values
    )
    number_of_edges, source = len(found), random.Random(plan.seed)
    attempts = rejected = duplicates = 0
    while len(found) < plan.samples and attempts < plan.max_attempts:
        attempts += 1
        chosen = list[Exact]()
        for parameter, values in zip(parameters, edges, strict=True):
            chosen.append(random_value(source, parameter, values, chosen))
        row = row_of(parameters, chosen)
        if not all(map(is_possible, chosen, parameters)):
            rejected += 1
        elif row in found:
            duplicates += 1
        else:
            found[row] = None
    return Sample(tuple(found), size, number_of_edges, attempts, rejected, duplicates)


def row_of(parameters: Sequence[Parameter], values: Sequence[Exact]) -> Row:
    return tuple(
        Argument(parameter.name, parameter.kind, value)
        for parameter, value in zip(parameters, values, strict=True)
    )


def is_possible(value: Exact, parameter: Parameter) -> bool:
    is_exact = type(value) is not int or is_short(value)
    return is_exact and problem_with(value, parameter) is None


# --- One type --------------------------------------------------------------------------------


def limits_of(parameter: Parameter) -> tuple[int | None, int | None]:
    """Return the smallest and the largest number. None means that there is no limit."""
    low = [n + (kind == "gt") for kind, n in parameter.limits if kind in ("ge", "gt")]
    high = [n - (kind == "lt") for kind, n in parameter.limits if kind in ("le", "lt")]
    return max(low, default=None), min(high, default=None)


def without_none(parameter: Parameter) -> Parameter | None:
    """Return the parameter with the type X for `X | None`, else None."""
    is_optional = parameter.none_symbol is not None
    return replace(parameter, none_symbol=None) if is_optional else None


def size_of(parameter: Parameter) -> int | None:
    """Return the number of values, or None if there is no end."""
    if other := without_none(parameter):
        size = size_of(other)
        return None if size is None else size + 1
    if parameter.type == "bool":
        return 2
    if parameter.type == "str":
        return len(parameter.choices) or None
    low, high = limits_of(parameter)
    return None if low is None or high is None else max(0, high - low + 1)


def values_of(parameter: Parameter) -> Sequence[Exact]:
    """Return all values of a type with an end."""
    if other := without_none(parameter):
        return (None, *values_of(other))
    if parameter.type == "bool":
        return (False, True)
    low, high = limits_of(parameter)
    return parameter.choices or range(low or 0, (high or 0) + 1)


def edges_of(parameter: Parameter) -> list[Exact]:
    """Return the values that each run must contain. The first one is the simplest."""
    if other := without_none(parameter):
        edges = edges_of(other)
        return [None, *edges] if edges else []  # None must not hide a type without values
    if parameter.type == "bool" or parameter.choices:
        return [*values_of(parameter)]
    if parameter.type == "str":
        return [*EDGES]
    low, high = limits_of(parameter)
    numbers = {-1, 0, 1}
    numbers |= set() if low is None else {low, low + 1}
    numbers |= set() if high is None else {high - 1, high}
    possible = [number for number in numbers if is_possible(number, parameter)]
    return [*sorted(possible, key=lambda number: (abs(number), number < 0))]


def random_value(
    source: random.Random, parameter: Parameter, edges: Sequence[Exact], earlier: Sequence[Exact]
) -> Exact:
    """Return a value of the type, or a number outside of its limits.

    `earlier` has the other values of the same input. A function often compares two of them.
    """
    if other := without_none(parameter):
        is_none = source.randrange(NONE_RATE) == 0
        return None if is_none else random_value(source, other, edges[1:], earlier)
    if parameter.type == "bool" or parameter.choices:
        return source.choice(edges)
    same = [value for value in earlier if type(value).__name__ == parameter.type]
    is_near = bool(same) and source.randrange(4) == 0
    if parameter.type == "str":
        length = source.randint(0, LONGEST)
        return source.choice(same) if is_near else "".join(characters(source, length))
    low, high = limits_of(parameter)
    most = BITS
    if low is not None and high is not None:
        if not is_near and source.randrange(2) == 0:
            return source.randint(low, high)
        most = min(BITS, (high - low).bit_length())
    start = source.choice(same if is_near else edges)
    assert type(start) is int
    distance = source.getrandbits(source.randint(0, 3 if is_near else most))
    sign = source.choice((-1, 1))
    numbers = start + sign * distance, start - sign * distance
    return next((number for number in numbers if is_possible(number, parameter)), numbers[0])


def characters(source: random.Random, length: int) -> Iterator[str]:
    """Return ASCII characters, spaces, and any other character, with the same probability."""
    for _ in range(length):
        match source.randrange(3):
            case 0:
                yield chr(source.randrange(0x20, 0x7F))
            case 1:
                yield source.choice(SPACES)
            case _:  # often a small number, because the most used characters are there
                end = source.choice((0x100, 0x3000, 0x110000 - len(SURROGATES)))
                number = source.randrange(end)
                is_after = number >= SURROGATES.start
                yield chr(number + len(SURROGATES) if is_after else number)


# --- A smaller input -------------------------------------------------------------------------


def smaller(row: Row, parameters: Sequence[Parameter]) -> list[Row]:
    """Return simpler inputs. Each one has another value for only one parameter."""
    return [
        (*row[:place], Argument(argument.name, argument.kind, value), *row[place + 1 :])
        for place, (argument, parameter) in enumerate(zip(row, parameters, strict=True))
        for value in simpler(argument.value, parameter)
    ]


def simpler(value: Exact, parameter: Parameter) -> list[Exact]:
    if other := without_none(parameter):
        return [] if value is None else [None, *simpler(value, other)]
    if parameter.type == "bool" or parameter.choices:
        values = values_of(parameter)
        return [*values[: values.index(value)]]
    if isinstance(value, str):
        length = len(value)
        sizes = [max(1, length // part) for part in (1, 2, 4, PARTS)]
        parts = [(n, min(n + size, length)) for size in sizes for n in range(0, length, size)]
        cuts = [value[:start] + value[end:] for start, end in parts]
        plain = [value[:start] + "a" * (end - start) + value[end:] for start, end in parts]
        return [text for text in dict.fromkeys([*cuts, *plain]) if text != value]
    [start, *_] = edges_of(parameter)
    assert type(start) is int
    assert type(value) is int
    distance, sign, size = abs(value - start), 1 if value > start else -1, 1
    steps = {0} if distance else set[int]()
    while size < distance:  # near the start and near the value, on each scale
        near = range(size, min(distance, size * STEP), size)
        steps |= {*near} | {distance - step for step in near}
        size *= STEP
    return [start + sign * step for step in sorted(steps)]


def weight(row: Row, parameters: Sequence[Parameter]) -> int:
    """Return a number that is smaller for a simpler input."""

    def weight_of(value: Exact, parameter: Parameter) -> int:
        if other := without_none(parameter):
            return 0 if value is None else 1 + weight_of(value, other)
        if parameter.type == "bool" or parameter.choices:
            return values_of(parameter).index(value)
        if isinstance(value, str):
            return sum(1 if character == "a" else 2 for character in value)
        [start, *_] = edges_of(parameter)
        assert type(start) is int and type(value) is int
        return abs(value - start)

    return sum(weight_of(argument.value, p) for argument, p in zip(row, parameters, strict=True))
