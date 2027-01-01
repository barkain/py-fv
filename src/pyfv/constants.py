"""Read the constants of a module, for example `LIMIT = 24 * 60`, and the members of an enum.

The text must give the value, because a proof is about text. So a value from a file, from the
environment or from a call is not a constant. Python must also have this value after the import.
"""

import ast
import builtins
import copy
import operator
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, EnumType, IntEnum, StrEnum, auto, unique
from typing import Any

from pyfv.isolation import OWN, PROOF, Untranslatable, all_code, fact, one_proof, plain
from pyfv.source import TEXTS, Definition, Module, class_module, find, is_same, reject


@dataclass(frozen=True, slots=True)
class Member:
    """A member of an enum. Its value is not a part of this."""

    enum: type
    name: str


type Constant = int | str | Member | None  # a bool is an int too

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
        case ast.Attribute(value=owner, attr=name) if enum := enum_of(find(owner, module)):
            if name not in (names := members_of(enum)):
                raise reject(node, module, "the enum has no member with this name")
            return Member(enum, names[name])
        case ast.Name() | ast.Attribute():
            found = find(node, module)
            if text := text_of_constant(found):
                constant = value_in_source(found, text)
                if is_value(found.value, constant):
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
    value: Constant = known[place]
    return value


def is_value(live: Any, constant: Constant) -> bool:
    """Return True if the program has this value."""
    if isinstance(constant, Member):
        return live is vars(constant.enum)["_member_map_"][constant.name]
    return type(live) is type(constant) and bool(live == constant)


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


# --- Enums -----------------------------------------------------------------------------------

ENUM_TYPES = (Enum,), (StrEnum,), (IntEnum,), (str, Enum), (int, Enum)
FOR_TEXT = {"__str__", "__repr__", "__format__"}  # no proof makes a text from a member


def is_enum(tp: Any) -> bool:
    return type(tp) is EnumType


def enum_of(found: Any) -> Any | None:
    """Return the enum that a name means, else None."""
    if not isinstance(found, Definition) or not is_enum(found.value):
        return None
    owner, name = vars(found.value).get("__module__"), found.value.__name__
    if (plain(owner, str), plain(name, str)) != (found.module.name, found.name):
        raise Untranslatable(f"Python uses another {found.name} than {found.module.name}")
    return found.value


@fact
def members_of(cls: Any) -> dict[str, str]:
    """Return the name of the member for each name in an enum, because two names can mean one.

    A program can change a class after its creation. So py-fv makes the enum again, only from the
    values in the source, and compares the two.
    """
    name, module = plain(cls.__name__, str), class_module(cls)
    node = module.source.definitions.get(name)
    if not isinstance(node, ast.ClassDef) or module.names.get(name) is not cls:
        raise Untranslatable(f"{name} must have one definition, at the top level of its module")
    bases = tuple(base_of_enum(base, module) for base in node.bases)
    if bases not in ENUM_TYPES or node.keywords or node.type_params:
        raise reject(node, module, "the base of an enum must be Enum, StrEnum or IntEnum")
    if any(find(decorator, module) is not unique for decorator in node.decorator_list):
        raise reject(node, module, "the only supported decorator of an enum is `unique`")
    members = [item for item in node.body if isinstance(item, ast.Assign)]
    methods = {name_of_method(item, module) for item in node.body if item not in members}
    if not members:
        raise reject(node, module, "the enum has no members")

    copied = copy.copy(node)
    copied.bases = [ast.copy_location(ast.Name(base.__name__, ast.Load()), node) for base in bases]
    copied.decorator_list = [
        ast.copy_location(ast.Name("unique", ast.Load()), old) for old in node.decorator_list
    ]
    copied.body = [member_in(item, members, bases, module) for item in members]
    code = compile(ast.Module([copied], []), OWN, "exec", dont_inherit=True)
    names = {"__name__": module.name, "auto": auto, "unique": unique}
    names |= {base.__name__: base for base in bases}
    with one_proof() as proof:
        proof.compiled += all_code(code)
        exec(code, names)
    created: Any = names[name]
    if not is_same_enum(cls, created, methods):
        raise Untranslatable(f"{name}: Python uses a different enum than its source file")
    return {key: vars(member)["_name_"] for key, member in created.__members__.items()}


def base_of_enum(node: ast.expr, module: Module) -> Any:
    if isinstance(node, ast.Name) and node.id == "str" and "str" not in module.names:
        return vars(builtins).get("str")  # `find` does not know it, because a proof has no `str`
    return find(node, module)


def name_of_method(item: ast.stmt, module: Module) -> str:
    """Return the name of a method, or an empty text for a comment. No proof calls a method."""
    match item:
        case ast.Expr(value=ast.Constant()):
            return ""
        case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name):
            if not name.startswith("_") or name in FOR_TEXT:
                return name
            raise reject(item, module, "this method can change the members of the enum")
    raise reject(item, module, "an enum can only have members and methods")


def member_in(
    item: ast.Assign, members: list[ast.Assign], bases: tuple[Any, ...], module: Module
) -> ast.stmt:
    """Return the statement for a member, with its value."""
    match item.targets:
        case [ast.Name(id=name)]:
            pass
        case _:
            raise reject(item, module, "a member needs one name")
    if name.startswith("_") or any(name in vars(c) for base in bases for c in base.__mro__):
        raise reject(item, module, "Python already uses this name")
    for part in ast.walk(item.value):
        if isinstance(part, ast.Name) and any(
            part.id == ast.unparse(m.targets[0]) for m in members
        ):
            raise reject(item, module, "a value must not use another member")
    match item.value:
        case ast.Call(func=function, args=[], keywords=[]) if find(function, module) is auto:
            value: ast.expr = ast.Call(ast.Name("auto", ast.Load()), [], [])
        case _:
            constant = read_constant(item.value, module)
            if isinstance(constant, Member):
                raise reject(item, module, "a value must be an int, a bool, a text or None")
            value = ast.Constant(constant)
    made = ast.Assign(item.targets, value)
    return ast.fix_missing_locations(ast.copy_location(made, item))


def is_same_enum(cls: Any, created: Any, methods: set[str]) -> bool:
    """Compare an enum of the program with the one that py-fv made. `is_same` tells how."""
    # A proof has no call such as `Status("open")`, and it does not use the last two attributes.
    hidden = TEXTS | methods | {"_value2member_map_", "__static_attributes__"}
    own, new = plain(dict[str, Any](vars(cls)), dict), vars(created)
    order: tuple[type, ...] = type.__dict__["__mro__"].__get__(cls)
    expected = (cls, *created.__mro__[1:])
    has_same_bases = len(order) == len(expected) and all(map(operator.is_, order, expected))
    if not has_same_bases or own.keys() - hidden != new.keys() - hidden:
        return False
    ours, theirs = plain(own["_member_map_"], dict), new["_member_map_"]
    if list(ours) != list(theirs) or any(type(member) is not cls for member in ours.values()):
        return False
    twins = {id(created): cls, **{id(member): ours[key] for key, member in theirs.items()}}
    return all(is_same(own[key], new[key], twins) for key in new.keys() - hidden) and all(
        is_same(vars(ours[key]), vars(member), twins) for key, member in theirs.items()
    )
