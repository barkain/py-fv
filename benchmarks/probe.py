"""Can z3 and cvc5 decide goals with the values of docs/GENERAL.md?

The goals are written by hand. An outcome is a pair: its kind (0 = normal, else an exception) and
its value. The script fails if a solver does not give the expected answer.

Usage: uv run python benchmarks/probe.py
"""

import time
from typing import Any

import z3

from pyfv.solve import Status, solve
from pyfv.translate import Goal

type Outcome = tuple[Any, Any]
NORMAL, VALUE_ERROR, INDEX_ERROR = map(z3.IntVal, range(3))
OTHER = z3.Int("value_of_an_exception")  # nothing may depend on it


def same(a: Outcome, b: Outcome) -> Any:
    return z3.And(a[0] == b[0], z3.Implies(a[0] == NORMAL, a[1] == b[1]))


def choose(condition: Any, a: Outcome, b: Outcome) -> Outcome:
    return z3.If(condition, a[0], b[0]), z3.If(condition, a[1], b[1])


def optional_values() -> dict[str, tuple[Any, bool]]:
    n, limit, is_none = z3.Int("n"), z3.Int("limit"), z3.Bool("limit_is_none")

    def outcome(value: Any) -> Outcome:
        return choose(n < 0, (VALUE_ERROR, OTHER), (NORMAL, value))

    model = outcome(z3.If(is_none, n, z3.If(n <= limit, n, limit)))
    is_set, is_true = z3.Not(is_none), z3.And(z3.Not(is_none), limit != 0)
    return {
        "`limit is not None and n > limit`": (
            same(outcome(z3.If(z3.And(is_set, n > limit), limit, n)), model),
            True,
        ),
        "`limit and n > limit`": (
            same(outcome(z3.If(z3.And(is_true, n > limit), limit, n)), model),
            False,
        ),
    }


def texts() -> dict[str, tuple[Any, bool]]:
    prefix, name = z3.String("prefix"), z3.String("name")
    both, size = z3.Concat(prefix, name), z3.Length(prefix)
    model = z3.If(z3.SubString(name, 0, size) == prefix, name, both)
    changed = z3.Replace(name, "a", "b")  # only the first one, unlike `str.replace`
    return {
        "`startswith` is the same as a slice": (
            z3.If(z3.PrefixOf(prefix, name), name, both) == model,
            True,
        ),
        "`in` is the same as `startswith`": (
            z3.If(z3.Contains(name, prefix), name, both) == model,
            False,
        ),
        "`(prefix + name).removeprefix(prefix) == name`": (
            z3.SubString(both, size, z3.Length(name)) == name,
            True,
        ),
        "a replacement of the first `a` removes each `a`": (
            z3.Not(z3.Contains(changed, z3.StringVal("a"))),
            False,
        ),
    }


def sequences() -> dict[str, tuple[Any, bool]]:
    xs, ys = (z3.Const(name, z3.SeqSort(z3.IntSort())) for name in ("xs", "ys"))
    size = z3.Length(xs)

    def item(index: Any) -> Outcome:
        place = z3.If(index < 0, index + size, index)
        is_valid = z3.And(place >= 0, place < size)
        return choose(is_valid, (NORMAL, xs[place]), (INDEX_ERROR, OTHER))

    last = item(z3.IntVal(-1))
    return {
        "`xs[-1]` is the same as `xs[len(xs) - 1]`": (same(last, item(size - 1)), True),
        "`xs[-1]` is the same as `xs[len(xs) - 2]`": (same(last, item(size - 2)), False),
        "`len(xs + ys) == len(xs) + len(ys)`": (
            z3.Length(z3.Concat(xs, ys)) == size + z3.Length(ys),
            True,
        ),
    }


def enums() -> dict[str, tuple[Any, bool]]:
    """An enum has a fixed number of members, so a member is a small number."""
    score, limit, is_none = z3.Int("score"), z3.Int("limit"), z3.Bool("limit_is_none")
    allow, block, log = (z3.IntVal(number) for number in range(3))
    action = z3.Int("action")
    is_member = z3.Or(*[action == member for member in (allow, block, log)])
    code = z3.If(z3.And(z3.Not(is_none), score > limit), block, action)
    model = z3.If(is_none, action, z3.If(score > limit, block, action))
    return {
        "a result that is an enum": (z3.Implies(is_member, code == model), True),
        "each member is `BLOCK` or `LOG`": (
            z3.Implies(is_member, z3.Or(action == block, action == log)),
            False,
        ),
    }


def sorting() -> dict[str, tuple[Any, bool]]:
    """`sorted` is an unknown function. Equal inputs and equal keys give equal results."""
    items = z3.SeqSort(z3.IntSort())
    order, xs = z3.Function("sorted by the key", items, items), z3.Const("xs", items)
    size = z3.Length(xs)
    keeps_size = z3.Length(order(xs)) == size
    code = choose(z3.Length(order(xs)) > 0, (NORMAL, order(xs)[0]), (INDEX_ERROR, OTHER))
    model = choose(size == 0, (INDEX_ERROR, OTHER), (NORMAL, order(xs)[0]))
    return {
        "`sorted(xs)[0]` on both sides": (z3.Implies(keeps_size, same(code, model)), True),
        "`sorted(xs) == xs`": (z3.Implies(keeps_size, order(xs) == xs), False),
    }


def division() -> dict[str, tuple[Any, bool]]:
    a, b = z3.Ints("a b")
    floor = z3.If(b > 0, a / b, (-a) / (-b))  # `/` of z3 is the Euclidean division
    rest = a - floor * b
    has_sign = z3.If(b > 0, z3.And(rest >= 0, rest < b), z3.And(b < rest, rest <= 0))
    return {
        "`a % b` has the sign of `b`": (z3.Implies(b != 0, has_sign), True),
        "`a // b` is the Euclidean division": (z3.Implies(b != 0, floor == a / b), False),
    }


def mappings() -> dict[str, tuple[Any, bool]]:
    values = z3.Array("values", z3.StringSort(), z3.IntSort())
    keys = z3.Array("keys", z3.StringSort(), z3.BoolSort())
    k, other = z3.String("k"), z3.String("other")

    def get(key: Any) -> Any:
        return z3.If(keys[key], values[key], 0)

    model = choose(keys[k], (NORMAL, values[k]), (NORMAL, z3.IntVal(0)))
    return {
        "`d[k] if k in d else 0` is the same as `d.get(k, 0)`": (
            same(model, (NORMAL, get(k))),
            True,
        ),
        "`d.get(k, 0)` is the same for each key": (get(k) == get(other), False),
    }


def floats() -> dict[str, tuple[Any, bool]]:
    x, y, w = (z3.FP(name, z3.Float64()) for name in "xyw")
    mode, two = z3.RNE(), z3.FPVal(2.0, z3.Float64())
    finite = z3.And(*[z3.Not(z3.Or(z3.fpIsNaN(v), z3.fpIsInf(v))) for v in (x, y, w)])
    left = z3.fpAdd(mode, z3.fpAdd(mode, x, y), w)
    right = z3.fpAdd(mode, x, z3.fpAdd(mode, y, w))
    order = z3.fpAdd(mode, x, y) == z3.fpAdd(mode, y, x)
    double = z3.fpMul(mode, x, two) == z3.fpAdd(mode, x, x)
    return {
        "`x + y == y + x`": (z3.Implies(finite, order), True),
        "`(x + y) + w == x + (y + w)`": (z3.Implies(finite, z3.fpEQ(left, right)), False),
        "`x * 2 == x + x`": (z3.Implies(finite, double), True),
    }


def main() -> None:
    groups = (optional_values, enums, texts, sequences, sorting, division, mappings, floats)
    goals = {name: goal for group in groups for name, goal in group().items()}
    for name, (claim, is_true) in goals.items():
        start = time.perf_counter()
        check = solve(Goal(name, "", (), claim), 20_000)
        seconds = time.perf_counter() - start
        print(f"{check.status:8} {seconds:5.2f} s  {name}")
        answers = set(check.answers.values())
        if check.status is not (Status.PROVED if is_true else Status.REFUTED) or len(answers) != 1:
            raise SystemExit(f"unexpected answers: {check.answers}")
    print(f"{len(goals)} goals, and both solvers gave each expected answer")


if __name__ == "__main__":
    main()
