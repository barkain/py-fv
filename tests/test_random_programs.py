"""Compare the verdict on random programs with what Python does.

If py-fv says PROVED, then the code must give the same result as the model for every input
that we try, and must not raise an error.
"""

import itertools
from collections.abc import Iterator
from types import ModuleType
from typing import Any

import pytest
from conftest import MakeModule
from random_programs import pair

from pyfv import prove
from pyfv.translate import hints, item_type, limit_rule, resolve

NUMBERS = (-3, -2, -1, 0, 1, 2, 3, 7)
GROUPS, SIZE = 20, 25


def values(tp: Any) -> list[Any]:
    """Return small values that respect a type. A dataclass drops values that it rejects."""
    if item := item_type(tp):
        some = values(item)
        return [(), *((a,) for a in some), *itertools.product(some[:5], repeat=2)]
    tp = resolve(tp)
    if tp is int:
        return list(NUMBERS)
    if isinstance(tp, type):
        made = []
        for n in values(hints(tp)["n"]):
            try:
                made.append(tp(n))
            except AssertionError:
                continue
        return made
    limits = tp.__metadata__
    return [n for n in NUMBERS if all(limit_rule(limit, n) for limit in limits)]


def run(function: Any, arguments: tuple[Any, ...]) -> Any:
    try:
        return function(*arguments)
    except Exception as error:
        return type(error)


def differences(module: ModuleType) -> Iterator[str]:
    types = [tp for name, tp in hints(module.model).items() if name != "return"]
    for arguments in itertools.product(*map(values, types)):
        expected, actual = run(module.model, arguments), run(module.code, arguments)
        if type(expected) is not int or type(actual) is not int or expected != actual:
            yield f"{arguments}: model {expected}, code {actual}"


@pytest.mark.parametrize("group", range(GROUPS))
def test_a_proved_program_is_correct(make_module: MakeModule, group: int) -> None:
    proved = 0
    for seed in range(group * SIZE, (group + 1) * SIZE):
        source = pair(seed)
        module = make_module(source)
        if prove(module.code, module.model, timeout_ms=1_000).ok:
            proved += 1
            wrong = next(differences(module), None)
            assert wrong is None, f"seed {seed}, {wrong}\n{source}"
    assert proved, "no program was proved, so this test checked nothing"
