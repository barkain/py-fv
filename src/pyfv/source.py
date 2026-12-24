"""Find the source of a function or class, and reject it if Python runs something else.

A proof is about a syntax tree. It is true for the program only if both have the same meaning.
"""

import ast
import dataclasses
import inspect
import sys
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from types import CodeType, FunctionType
from typing import Any

SPECIAL = inspect.CO_GENERATOR | inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR


class Untranslatable(Exception):
    """The code uses something outside the supported subset."""


def location(node: ast.AST, owner: Any) -> str:
    path = inspect.getsourcefile(owner) or "?"
    return f"{path.rsplit('/', 1)[-1]}:{getattr(node, 'lineno', '?')}"


def reject(node: ast.AST, owner: Any, reason: str) -> Untranslatable:
    code = ast.unparse(node).splitlines()[0]
    return Untranslatable(f"{location(node, owner)}: `{code}`: {reason}")


def all_code(code: CodeType) -> Iterator[CodeType]:
    yield code
    for constant in code.co_consts:
        if isinstance(constant, CodeType):
            yield from all_code(constant)


@cache
def read(content: bytes) -> tuple[ast.Module, frozenset[CodeType]]:
    """Return the syntax tree of a file, and all the code that Python makes from it."""
    compiled = compile(content, "source", "exec", dont_inherit=True)
    return ast.parse(content), frozenset(all_code(compiled))


def source_of(target: Any) -> tuple[ast.Module, frozenset[CodeType]]:
    """Read the whole file. The text of one function can lose its indentation or its scope."""
    if target.__qualname__ != target.__name__:
        raise Untranslatable(f"{target.__qualname__} must be at the top level of a module")
    try:
        path = inspect.getsourcefile(target)
    except TypeError:
        path = None
    if path is None or not Path(path).is_file():
        raise Untranslatable(f"{target.__name__} has no source file")
    return read(Path(path).read_bytes())


@cache
def function_node(function: Any) -> ast.FunctionDef:
    """Return the source of a function, if the source is all there is to it."""
    if not isinstance(function, FunctionType) or hasattr(function, "__wrapped__"):
        raise Untranslatable(f"{function!r} is not a plain Python function")
    name, code = function.__name__, function.__code__
    tree, compiled = source_of(function)
    nodes = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == name
        and node.name == code.co_qualname
        and node.lineno == code.co_firstlineno  # different if the function has a decorator
    ]
    if len(nodes) != 1 or nodes[0].decorator_list or function.__closure__:
        raise Untranslatable(
            f"{name} must be a plain function without decorators, at the top level of a module"
        )
    if code not in compiled:
        raise Untranslatable(f"{name}: Python runs different code than its source file")
    node, args = nodes[0], nodes[0].args
    if args.vararg or args.kwarg or args.defaults or any(args.kw_defaults):
        raise Untranslatable(f"{name} uses defaults, *args or **kwargs")
    check_whole_body(node, code, function)
    return node


def check_whole_body(node: ast.FunctionDef, code: CodeType, owner: Any) -> None:
    """Reject code that changes how the whole function runs.

    The translation skips unreachable code and the message of an `assert`. Python compiles them
    too, so a `yield` or a new local name in such a place still changes the function.
    """
    if code.co_flags & SPECIAL:
        raise Untranslatable(f"{owner.__name__}: {node.name} is a generator, so nothing runs it")
    # Python decides at compile time which names are local. A local name never means a global.
    local = {*code.co_varnames, *code.co_cellvars}
    for call in ast.walk(node):
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id in local:
            raise reject(call, owner, "this calls a local name")


@cache
def class_asserts(cls: type) -> tuple[ast.expr, ...]:
    """Return the `assert` conditions in `__post_init__`, after checking the class is plain."""
    name = cls.__name__
    params = getattr(cls, "__dataclass_params__", None)
    if params is None or not params.frozen or not params.init or len(cls.__mro__) != 2:
        raise Untranslatable(f"{name} must be a frozen dataclass without base classes")
    tree, _ = source_of(cls)
    nodes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == name]
    if len(nodes) != 1 or nodes[0] not in tree.body:
        raise Untranslatable(f"{name} must be defined once, at the top level of its module")
    node = nodes[0]
    names = vars(sys.modules[cls.__module__])
    if type(cls) is not type or node.keywords:
        raise Untranslatable(f"{name} must not have a metaclass or other class arguments")
    if not is_only_dataclass(node.decorator_list, names):
        raise Untranslatable(f"{name} must have only the decorator @dataclass")

    annotated = list(inspect.get_annotations(cls))
    for used in annotated:
        # For example, `__class__` cannot store a number, and `mro` has a method as its default.
        if used.startswith("__") or hasattr(type, used):
            raise Untranslatable(f"{name}: Python already uses the field name {used}")
    if annotated != [field.name for field in dataclasses.fields(cls)]:
        raise Untranslatable(f"{name}: InitVar, ClassVar and KW_ONLY are not supported")

    asserts: list[ast.expr] = []
    methods: list[ast.FunctionDef] = []
    for item in node.body:
        match item:
            case ast.AnnAssign(value=None) | ast.Expr(value=ast.Constant()):
                pass
            case ast.FunctionDef(name="__post_init__", body=body, decorator_list=[]):
                methods.append(item)
                if ast.unparse(item.args) != "self":
                    raise reject(item, cls, "the only parameter must be `self`")
                for statement in body:
                    if not isinstance(statement, ast.Assert):
                        raise reject(statement, cls, "only `assert` is allowed in __post_init__")
                    asserts.append(statement.test)
            case _:
                raise reject(item, cls, "only plain fields and __post_init__ are supported")
    for part in (n for test in asserts for n in ast.walk(test)):
        word = part.id if isinstance(part, ast.Name) else getattr(part, "attr", "")
        if word.startswith("__"):
            raise reject(part, cls, "Python renames a private name inside a class")
    if len(methods) > 1:
        raise reject(methods[0], cls, "Python uses only the last definition of __post_init__")
    if contents(cls) != contents(create_again(node, tree, names)):
        raise Untranslatable(f"{name}: Python uses a different class than its source file")
    for method in methods:
        check_whole_body(method, vars(cls)["__post_init__"].__code__, cls)
    if asserts and not __debug__:
        raise Untranslatable(f"{name}: Python removes `assert` with the option -O")
    return tuple(asserts)


def create_again(node: ast.ClassDef, tree: ast.Module, names: dict[str, Any]) -> type:
    """Run the class statement again. A module can change a class after its first creation."""
    future = [n for n in tree.body if isinstance(n, ast.ImportFrom) and n.module == "__future__"]
    code = compile(ast.Module([*future, node], []), "source", "exec", dont_inherit=True)
    created: dict[str, type] = {}
    exec(code, names, created)
    return created[node.name]


def contents(cls: type) -> dict[str, Any]:
    """Return a value for each attribute of a class. Equal values have the same behavior."""
    return {
        key: (value.__code__, value.__defaults__, value.__kwdefaults__)
        if isinstance(value, FunctionType)
        else repr(value)
        for key, value in vars(cls).items()
    }


def is_only_dataclass(decorators: list[ast.expr], names: dict[str, Any]) -> bool:
    """Return True if the only decorator is `@dataclass(...)` of the standard library."""
    match decorators:
        case [ast.Call(func=ast.Name(id=name))]:
            return names.get(name) is dataclasses.dataclass
        case [ast.Call(func=ast.Attribute(value=ast.Name(id=name), attr="dataclass"))]:
            return names.get(name) is dataclasses
    return False
