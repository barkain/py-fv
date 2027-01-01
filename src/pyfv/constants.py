"""Read the constants of a module, for example `LIMIT = 24 * 60`.

The text must give the value, because a proof is about text. So a value from a file, from the
environment or from a call is not a constant. Python must also have this value after the import.
"""

import ast
import operator
from collections.abc import Callable
from typing import Any

from pyfv.isolation import PROOF
from pyfv.source import Definition, Module, find, reject

type Constant = int | str | None  # a bool is an int too

MOST_BITS = 10_000  # Python does not show a number with more than 4300 digits

ARITHMETIC: dict[type[ast.operator], Callable[[int, int], int]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Pow: operator.pow,
}


def read_constant(node: ast.expr, module: Module) -> Constant:
    """Return the value of this text, and compare each name in it with the program."""
    value = calculated(node, module)
    if isinstance(value, int) and value.bit_length() > MOST_BITS:
        raise reject(node, module, "this number is too large")
    return value


def calculated(node: ast.expr, module: Module) -> Constant:
    match node:
        case ast.Constant(value=int() | str() | None as value):
            return value
        case ast.UnaryOp(op=ast.USub(), operand=operand):
            return -read_number(operand, module)
        case ast.BinOp(left=left, op=op, right=right) if type(op) in ARITHMETIC:
            a, b = read_number(left, module), read_number(right, module)
            # A result has more than `(a.bit_length() - 1) * b` bits, and at most two times as many.
            if type(op) is ast.Pow and (b < 0 or (a.bit_length() - 1) * b >= MOST_BITS):
                raise reject(node, module, "the exponent is too large, or it is negative")
            return ARITHMETIC[type(op)](a, b)
        case ast.Name() | ast.Attribute():
            found = find(node, module)
            if text := text_of_constant(found):
                constant = value_in_source(found, text)
                if type(found.value) is type(constant) and found.value == constant:
                    return constant
                raise reject(node, module, "Python uses another value than the source file")
    raise reject(node, module, "a constant must be an int, a bool, a text or None, without a call")


def value_in_source(found: Definition, text: ast.expr) -> Constant:
    """Calculate each constant only one time in a proof.

    With `B = A + A`, `C = B + B` and so on, each new line would make the work two times longer.
    """
    proof = PROOF.get()
    known = proof.constants if proof else {}
    place = found.module.name, found.name
    if place not in known:
        known[place] = read_constant(text, found.module)
    return known[place]


def read_number(node: ast.expr, module: Module) -> int:
    value = read_constant(node, module)
    if type(value) is not int:
        raise reject(node, module, "expected a number")
    return value


def text_of_constant(found: Any) -> ast.expr | None:
    """Return the value in the source of a name, if the name can be a constant."""
    match found:
        case Definition(node=ast.Assign(value=value) | ast.AnnAssign(value=ast.expr() as value)):
            return value
    return None


def is_global(node: ast.expr, module: Module) -> bool:
    """Return True for `LIMIT` and `settings.LIMIT`, if the function has no such local name.

    Python decides this for the complete function. So a local name without a value is an error,
    and it never means the constant.
    """
    while isinstance(node, ast.Attribute):
        node = node.value
    return isinstance(node, ast.Name) and node.id not in module.local
