"""Read types as text.

py-fv never evaluates an annotation, because an annotation can run any code. It reads a small
language: `int`, `bool`, `Literal`, `Annotated` with limits, `tuple[X, ...]`, `X | None`, enums,
frozen dataclasses, and names for these. Then it compares the result with the type that Python
stores.
"""

import ast
import gc
import inspect
import typing
from types import FunctionType, GenericAlias, NoneType, UnionType
from typing import Annotated, Any, ForwardRef, Literal, TypeAliasType

from annotated_types import Ge, Gt, Le, Lt

from pyfv.constants import enum_of, is_enum, members_of, read_number
from pyfv.isolation import Untranslatable, fact, plain
from pyfv.source import (
    Definition,
    Module,
    class_module,
    class_node,
    find,
    function_node,
    is_from_source,
    member,
    object_of,
    reject,
)

LIMITS: dict[type, str] = {Ge: "ge", Gt: "gt", Le: "le", Lt: "lt"}


def read_annotation(node: ast.expr, module: Module) -> Any:
    """Read the type of a parameter, a result or a field. The complete type can be a text."""
    if isinstance(node, ast.Constant) and type(node.value) is str:
        node = parse(node.value)
    return read_type(node, module)


def read_type(node: ast.expr, module: Module) -> Any:
    """Return a type without other names in it, for example `Annotated[int, Ge(0)]`.

    A part of a type, or the value of an alias, cannot be a text. Python looks for the names of
    such a text in the module that uses the alias, and not in the module that contains the text.
    Before Python 3.14, the text can also keep the meaning that it had in another module.
    """
    match node:
        case ast.Constant(value=str()):
            reason = "a part of a type, or the value of an alias, cannot be a text"
            raise reject(node, module, reason)
        case ast.Name() | ast.Attribute():
            found = find(node, module)
            if found is int or found is bool or found is str:  # a proof never finds `str`
                return found
            if isinstance(found, Definition):
                return defined_type(found)
        case ast.BinOp(left=left, op=ast.BitOr(), right=right):
            parts = [part for part in (left, right) if not is_none(part)]
            if len(parts) == 1:
                return optional(read_type(parts[0], module))
            raise reject(node, module, "the only supported union is `X | None`")
        case ast.Subscript(value=value, slice=part):
            parts = part.elts if isinstance(part, ast.Tuple) else [part]
            found = find(value, module)
            texts = [p.value for p in parts if isinstance(p, ast.Constant)]
            if found is tuple and len(parts) == 2 and texts[-1:] == [...]:
                return GenericAlias(tuple, (read_type(parts[0], module), ...))
            is_text = len(texts) == len(parts) and all(type(text) is str for text in texts)
            if found is Literal and is_text and texts:  # `Literal[()]` has no value at all
                return Literal[*texts]
            if found is typing.Optional and len(parts) == 1:
                return optional(read_type(parts[0], module))
            if found is Annotated and len(parts) > 1:
                limits = [read_limit(p, module) for p in parts[1:]]
                return Annotated[read_type(parts[0], module), *limits]
    raise reject(node, module, "this type is not supported")


def is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def parse(text: str) -> ast.expr:
    try:
        return ast.parse(text.strip(), mode="eval").body
    except SyntaxError as error:
        raise Untranslatable(f"the type {text!r} is not supported") from error


def defined_type(found: Definition) -> Any:
    match found.node:
        case ast.ClassDef() if enum := enum_of(found):
            members_of(enum)
            return enum
        case ast.ClassDef():
            cls = object_of(found)
            class_node(cls)
            return cls
        case ast.TypeAlias(value=value, type_params=[]):
            tp = read_type(value, found.module)
            if all(as_text(stored, found.module) == tp for stored in computed(found)):
                return tp
        case ast.Assign(value=value) | ast.AnnAssign(value=ast.expr() as value):
            tp = read_type(value, found.module)
            if as_text(found.value, found.module) == tp:
                return tp
    raise reject(found.node, found.module, "this type is not supported, or Python uses another one")


def computed(found: Definition) -> list[Any]:
    """Return the value of a `type` statement, or nothing if Python did not compute it yet.

    Python computes the value in a function, when a program reads `__value__` for the first time.
    The program can replace the alias, and then this function can do anything. So py-fv compares
    the function with the source, and does not call it.
    """
    # The function comes before the value. An alias from `TypeAliasType(...)` has no function.
    parts = gc.get_referents(found.value) if type(found.value) is TypeAliasType else []
    places = [index for index, part in enumerate(parts) if type(part) is FunctionType]
    if places and is_from_source(parts[places[0]], found.name, found.node, found.module):
        return parts[places[0] + 1 :]
    raise Untranslatable(f"Python uses another {found.name} than its source file")


def stored_annotations(
    function: Any, node: ast.FunctionDef, module: Module
) -> dict[str, Any] | None:
    """Return the annotations of a function, or None if Python did not compute them yet.

    Since Python 3.14, a function computes them later, as for a `type` statement.
    """
    compute = getattr(function, "__annotate__", None)
    if compute is not None and not is_from_source(compute, "__annotate__", node, module):
        raise Untranslatable(f"{node.name}: Python uses other types than the source file")
    return computed_annotations(function)


def computed_annotations(function: Any) -> dict[str, Any] | None:
    if getattr(function, "__annotate__", None) is None:
        return plain(function.__annotations__, dict)
    known = [vars(function), function.__globals__, function.__builtins__, function.__kwdefaults__]
    for part in gc.get_referents(function):
        if isinstance(part, dict) and not any(part is other for other in known):
            return plain(part, dict)
    return None


def annotations_of_class(cls: Any, module: Module) -> list[dict[str, Any] | None]:
    """Return all places where a dataclass stores the types of its fields.

    Each reader can use another place. For example, `typing.get_type_hints` uses the class, and a
    library for data validation can use the fields.
    """
    parts, name = vars(cls), cls.__name__
    in_fields = {key: item.type for key, item in parts["__dataclass_fields__"].items()}
    # Since Python 3.14, the class also has a function that computes its types.
    compute = parts.get("__annotate_func__")
    keys = [key for key in ("__annotations__", "__annotations_cache__") if key in parts]
    in_class = [plain(parts[key], dict) for key in keys]
    if compute is None:
        in_class = in_class or [{}]
    elif not is_from_source(compute, f"{name}.__annotate__", class_node(cls), module):
        raise Untranslatable(f"{name}: Python uses other types than the source file")
    in_init = computed_annotations(parts["__init__"])  # `class_node` compares its function
    if in_init is not None:
        in_init = dict(in_init)
        if in_init.pop("return", None) is not None:
            raise Untranslatable(f"{name}: Python uses other types than the source file")
    return [in_fields, *in_class, in_init]


def read_limit(node: ast.expr, module: Module) -> Any:
    """Return a limit, for example `Ge(0)`."""
    match node:
        case ast.Call(func=function, args=[value], keywords=[]):
            name = None
        case ast.Call(func=function, args=[], keywords=[ast.keyword(arg=name, value=value)]):
            pass
        case _:
            raise reject(node, module, "this limit is not supported")
    kind = find(function, module)
    if kind not in LIMITS or name not in (None, LIMITS[kind]):
        raise reject(node, module, "this limit is not supported")
    return kind(read_number(value, module))


def as_text(live: Any, module: Module) -> Any:
    """Return a type that Python stores, in the form of `read_type`. This runs no other code."""
    kind = type(live)
    if live is int or live is bool or live is str or is_enum(live):
        return live
    if kind is str:
        return read_annotation(parse(live), module)
    if kind is ForwardRef:
        return reference_as_text(live, module)
    if kind is TypeAliasType:
        owner = Module(plain(live.__module__, str))
        found = member(owner, plain(live.__name__, str), owner)
        if isinstance(found, Definition) and found.value is live:
            return defined_type(found)
    if kind is type:
        class_node(live)
        return live
    if kind is GenericAlias and live.__origin__ is tuple:
        item, *rest = live.__args__ or (None,)
        if len(rest) == 1 and rest[0] is ...:
            return GenericAlias(tuple, (as_text(item, module), ...))
    if kind is type(Literal[""]) and all(type(t) is str for t in plain(live.__args__, tuple)):
        return live
    if kind is UnionType or kind is type(optional(int)):  # Python 3.14 has only one of them
        parts = plain(live.__args__, tuple)
        others = [part for part in parts if part is not NoneType]
        if (len(parts), len(others)) == (2, 1):
            return optional(as_text(others[0], module))
    if kind is type(Annotated[int, 0]):
        limits = [limit_as_text(limit, module) for limit in plain(live.__metadata__, tuple)]
        return Annotated[as_text(live.__origin__, module), *limits]
    raise Untranslatable("Python stores a type that is different from the source file")


def reference_as_text(live: Any, module: Module) -> Any:
    """Read the type of a field that had no value when Python 3.14 made the class.

    Before Python 3.14, this object comes from a text inside of another type (`read_type`).
    """
    text = plain(live.__forward_arg__, str)
    if live.__forward_module__ is not None or hasattr(live, "__forward_evaluated__"):
        raise Untranslatable(f"Python can use {text!r} with its meaning in another module")
    return read_type(parse(text), module)


def limit_as_text(live: Any, module: Module) -> Any:
    name = next((name for kind, name in LIMITS.items() if kind is type(live)), None)
    number = getattr(live, name) if name else None
    if type(number) is ForwardRef:  # Python 3.14: the name had no value at that time
        number = read_number(parse(plain(number.__forward_arg__, str)), module)
    if type(number) is not int:
        raise Untranslatable(f"a limit of type {type(live).__name__} is not supported")
    return type(live)(number)


def read_all(
    texts: dict[str, ast.expr], places: list[dict[str, Any] | None], module: Module, owner: str
) -> dict[str, Any]:
    """Read annotations. They must be the same as in each place where Python stores them.

    A place is None if Python did not compute the types yet.
    """
    types = {name: read_annotation(node, module) for name, node in texts.items()}
    for stored in places:
        if stored is None:
            continue
        for name in (*types, *stored):
            is_known = name in types and name in stored
            if not is_known or as_text(stored[name], module) != types[name]:
                raise Untranslatable(f"{owner}: Python uses another type for {name}")
    return types


@fact
def function_types(function: Any) -> dict[str, Any]:
    """Return the type of each parameter, and of `return`."""
    node = function_node(function)
    args = node.args
    texts = {a.arg: a.annotation for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    found = {name: text for name, text in (*texts.items(), ("return", node.returns)) if text}
    if missing := [name for name in (*texts, "return") if name not in found]:
        raise Untranslatable(f"{function.__name__}: no type for {', '.join(missing)}")
    module = Module(function.__module__)
    return read_all(found, [stored_annotations(function, node, module)], module, node.name)


@fact
def field_types(cls: type) -> dict[str, Any]:
    """Return the type of each field of a frozen dataclass."""
    texts = {
        item.target.id: item.annotation
        for item in class_node(cls).body
        if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)
    }
    module = class_module(cls)
    return read_all(texts, annotations_of_class(cls, module), module, cls.__name__)


def signature(target: Any) -> inspect.Signature:
    """Return how to call a function or a dataclass, from the source."""
    if type(target) is FunctionType:
        args = function_node(target).args
        kinds = {
            **{a.arg: inspect.Parameter.POSITIONAL_ONLY for a in args.posonlyargs},
            **{a.arg: inspect.Parameter.POSITIONAL_OR_KEYWORD for a in args.args},
            **{a.arg: inspect.Parameter.KEYWORD_ONLY for a in args.kwonlyargs},
        }
    else:  # `class_node` compared the options of the dataclass with the source
        is_keyword = class_node(target) and vars(target)["__dataclass_params__"].kw_only
        normal = inspect.Parameter.POSITIONAL_OR_KEYWORD
        kind = inspect.Parameter.KEYWORD_ONLY if is_keyword else normal
        kinds = dict.fromkeys(field_types(target), kind)
    return inspect.Signature([inspect.Parameter(name, kind) for name, kind in kinds.items()])


def item_type(tp: Any) -> Any | None:
    """Return X for `tuple[X, ...]`, else None."""
    return typing.get_args(tp)[0] if typing.get_origin(tp) is tuple else None


def optional(tp: Any) -> Any:
    """Return the type `X | None`. For some types, `|` gives an object of another class."""
    return typing.Optional[tp]  # noqa: UP045


def other_than_none(tp: Any) -> Any | None:
    """Return X for `X | None`, else None."""
    if typing.get_origin(tp) is not typing.Union:
        return None
    return next(part for part in typing.get_args(tp) if part is not NoneType)


def is_record(tp: Any) -> bool:
    """Return True for a dataclass. All other types in the form of `read_type` are known."""
    return type(tp) is type and tp is not int and tp is not bool and tp is not str
