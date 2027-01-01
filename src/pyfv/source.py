"""Read the source of a program, and reject it if Python runs something else.

A proof is about text. It is true for the program only if the text is all there is to it. So
py-fv follows two rules:

- After the import, it runs no code of the project (`isolation`).
- Each name must have one definition in its file, and Python must use that definition.
"""

import ast
import builtins
import copy
import dis
import inspect
import sys
import typing
import warnings
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import Enum, IntEnum, StrEnum, auto, unique
from functools import cache
from importlib.util import resolve_name
from itertools import pairwise
from pathlib import Path
from types import (
    CellType,
    CodeType,
    FunctionType,
    GetSetDescriptorType,
    MemberDescriptorType,
    ModuleType,
)
from typing import Annotated, Any, Literal, cast

from annotated_types import Ge, Gt, Le, Lt

from pyfv.isolation import OWN, PROOF, Untranslatable, all_code, fact, is_plain, one_proof, plain

SPECIAL = inspect.CO_GENERATOR | inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR

# The names from libraries that have a meaning in the subset. py-fv does not read these files.
KNOWN: dict[str, dict[str, object]] = {
    "builtins": {"int": int, "bool": bool, "tuple": tuple, "min": min, "max": max},
    "typing": {"Annotated": Annotated, "Literal": Literal, "Optional": typing.Optional},
    "annotated_types": {"Ge": Ge, "Gt": Gt, "Le": Le, "Lt": Lt},
    "dataclasses": {"dataclass": dataclass},
    "enum": {"Enum": Enum, "StrEnum": StrEnum, "IntEnum": IntEnum, "auto": auto, "unique": unique},
}

# The text of the annotations is in these attributes. `field_types` reads them separately.
TEXTS = {"__annotations__", "__annotate__", "__annotate_func__", "__annotations_cache__", "__doc__"}


# --- Files and modules -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Source:
    """The content of a file."""

    tree: ast.Module
    code: dict[CodeType, int]  # all the code that Python makes from the file, with a number
    definitions: dict[str, ast.stmt]  # only names with exactly one definition


@cache
def read(content: bytes) -> Source:
    with warnings.catch_warnings():  # the program can choose what happens at a warning
        warnings.simplefilter("ignore")
        compiled = compile(content, "source", "exec", dont_inherit=True)
        tree = ast.parse(content)
    codes = {code: number for number, code in enumerate(all_code(compiled))}
    changes = Counter(name for name in changed_names(compiled, "NAME"))
    by_function = {name for code in codes for name in changed_names(code, "GLOBAL")}
    if any(isinstance(n, ast.ImportFrom) and n.names[0].name == "*" for n in ast.walk(tree)):
        return Source(tree, codes, {})  # `*` can define each name, so no name has one definition
    definitions = {
        name: statement
        for statement in tree.body
        for name in defined_names(statement)
        if changes[name] == 1 and name not in by_function
    }
    # `import shop.domain` and `import shop.billing` define the name `shop` in the same way.
    packages = Counter(
        alias.name.partition(".")[0]
        for statement in tree.body
        if isinstance(statement, ast.Import)
        for alias in statement.names
        if not alias.asname
    )
    for name, count in packages.items():
        if count == changes[name] and name not in by_function:
            definitions[name] = ast.Import([ast.alias(name)])
    return Source(tree, codes, definitions)


def changed_names(code: CodeType, kind: str) -> Iterator[str]:
    """Return each name that the code sets or deletes. The bytecode has no hidden cases."""
    for instruction in dis.get_instructions(code):
        if instruction.opname in (f"STORE_{kind}", f"DELETE_{kind}"):
            yield instruction.argval


def defined_names(statement: ast.stmt) -> list[str]:
    match statement:
        case ast.Import(names=names):
            return [alias.asname or alias.name.partition(".")[0] for alias in names]
        case ast.ImportFrom(names=names):
            return [alias.asname or alias.name for alias in names]
        case ast.FunctionDef(name=name) | ast.ClassDef(name=name):
            return [name]
        case (
            ast.TypeAlias(name=ast.Name(id=name))
            | ast.Assign(targets=[ast.Name(id=name)])
            | ast.AnnAssign(target=ast.Name(id=name), value=ast.expr())
        ):
            return [name]
    return []


def imports(statements: Iterable[ast.AST], package: str) -> set[str]:
    """Return all modules that these statements can import."""
    found: set[str] = set()
    for statement in statements:
        match statement:
            case ast.Import(names=aliases):
                for parts in (alias.name.split(".") for alias in aliases):
                    found |= {".".join(parts[: i + 1]) for i in range(len(parts))}
            case ast.ImportFrom(names=aliases):
                module = imported_module(statement, package)
                found |= {module, *(f"{module}.{alias.name}" for alias in aliases)}
    return found


def imported_module(statement: ast.ImportFrom, package: str) -> str:
    return resolve_name("." * statement.level + (statement.module or ""), package)


def package_of(module: "Module") -> str:
    """Return the package for a relative import."""
    if module.name == "__main__":  # `python -m shop.main`
        package = module.names.get("__package__")
        return package if type(package) is str else ""
    is_package = module.path is not None and module.path.stem == "__init__"
    return module.name if is_package else module.name.rpartition(".")[0]


@dataclass(frozen=True, slots=True)
class Module:
    """A module that Python has loaded, as one of its functions sees it."""

    name: str
    local: frozenset[str] = frozenset()  # the names that belong to this function

    @property
    def names(self) -> dict[str, Any]:
        """The global names as they are now."""
        module = plain(sys.modules, dict).get(self.name)
        # Another type of module can give other values for the names.
        return plain_names(module) if type(module) is ModuleType else {}

    @property
    def path(self) -> Path | None:
        file = self.names.get("__file__")
        return Path(file).absolute() if type(file) is str else None

    @property
    def source(self) -> Source:
        """The text of the module. This is the only place where py-fv reads code of the project.

        So `Proof.modules` contains each file on which a result depends.
        """
        if proof := PROOF.get():
            proof.modules.add(self.name)
        path = self.path
        is_python = path is not None and path.suffix == ".py" and path.is_file()
        return read(path.read_bytes() if path and is_python else b"")

    def inside(self, function: Any) -> "Module":
        """Python decides at compile time which names are local. They never mean a global name."""
        code = function.__code__
        return Module(self.name, frozenset((*code.co_varnames, *code.co_cellvars)))

    def imported(self, name: str) -> "Module":
        """Return a module that this one imports.

        Without this rule, `shop.domain` could work only because another file imports it.
        """
        # A name needs one definition at the top level, so no other `import` can count.
        if name not in imports(self.source.tree.body, package_of(self)):
            raise Untranslatable(f"{self.name} uses {name} without an import of this module")
        return Module(name)


@fact
def plain_names(module: Any) -> dict[str, Any]:
    names: dict[str, Any] = plain(module.__dict__, dict)
    return names


@dataclass(frozen=True, slots=True)
class Definition:
    """The statement that defines a name."""

    module: Module
    name: str
    node: ast.stmt

    @property
    def value(self) -> Any:
        return self.module.names.get(self.name)


def location(node: ast.AST, module: Module) -> str:
    return f"{module.path.name if module.path else '?'}:{getattr(node, 'lineno', '?')}"


def reject(node: ast.AST, module: Module, reason: str) -> Untranslatable:
    code = ast.unparse(node).splitlines()[0]
    return Untranslatable(f"{location(node, module)}: `{code}`: {reason}")


# --- Names -----------------------------------------------------------------------------------


def find(node: ast.expr, module: Module) -> Any:
    """Return what a name means: a Module, a Definition, or an object from KNOWN."""
    match node:
        case ast.Name(id=name) if name in module.names or name in module.source.definitions:
            return member(module, name, module)
        case ast.Name(id=name) if name in (known := builtin_names()):
            if vars(builtins).get(name) is not known[name]:
                raise Untranslatable(f"the program replaces the function {name} of Python")
            return known[name]
        case ast.Attribute(value=value, attr=name):
            owner = find(value, module)
            if isinstance(owner, Module):
                return member(owner, name, module)
            reason = "from a class, only the members of an enum are supported, without `.value`"
            raise reject(node, module, reason)
    raise reject(node, module, "this name is not supported")


def builtin_names() -> dict[str, object]:
    proof = PROOF.get()
    return KNOWN["builtins"] | (proof.names if proof else {})


def member(module: Module, name: str, user: Module) -> Any:
    """Return the meaning of a global name of a module, after a check that Python agrees."""
    found = read_member(module, name, user)
    match found:
        case Module():
            value: Any = sys.modules.get(found.name)
        case Definition():
            value = found.value
        case _:
            value = found
    if name not in module.names or module.names[name] is not value:
        raise Untranslatable(f"Python uses another {module.name}.{name} than its source file")
    return found


def read_member(module: Module, name: str, user: Module) -> Any:
    if module.name in KNOWN:
        if name not in KNOWN[module.name]:
            raise Untranslatable(f"{module.name}.{name} is not supported")
        return KNOWN[module.name][name]
    match module.source.definitions.get(name):
        case ast.Import(names=aliases):
            alias = next(a for a in aliases if name in defined_names(ast.Import([a])))
            return module.imported(alias.name if alias.asname else name)
        case ast.ImportFrom(names=aliases) as statement:
            original = next(a.name for a in aliases if name == (a.asname or a.name))
            source = module.imported(imported_module(statement, package_of(module)))
            return member(source, original, module)
        case ast.Assign(value=ast.Name() | ast.Attribute() as value) if not (
            isinstance(value, ast.Attribute) and isinstance(find(value.value, module), Definition)
        ):  # another name for it. But `Status.OPEN` is a value, and `constants.py` reads it
            return find(value, module)
        case None:
            if f"{module.name}.{name}" in sys.modules:
                return user.imported(f"{module.name}.{name}")
            raise Untranslatable(
                f"{module.name}.{name} must have exactly one definition, "
                "at the top level of its module"
            )
        case node:
            return Definition(module, name, node)


def object_of(found: Any) -> Any:
    """Return a function or a class. Reject it if another definition made it."""
    value: Any = found.value if isinstance(found, Definition) else None
    is_function = type(value) is FunctionType
    if not is_function and type(value) is not type:
        name = found.name if isinstance(found, Definition | Module) else str(found)
        raise Untranslatable(f"{name} must be a plain function, or a class without a metaclass")
    owner = value.__module__ if is_function else vars(value).get("__module__")
    if (plain(owner, str), plain(value.__name__, str)) != (found.module.name, found.name):
        raise Untranslatable(f"Python uses another {found.name} than {found.module.name}")
    return value


def load(reference: str) -> Any:
    """Return the function or the class that a reference `package.module:name` means."""
    module, _, name = reference.partition(":")
    with one_proof():
        return object_of(member(Module(module), name, Module(module)))


# --- Functions -------------------------------------------------------------------------------


@fact
def function_node(function: Any) -> ast.FunctionDef:
    """Return the source of a function, if the source is all there is to it."""
    # Python reads the types in another way with `__wrapped__` or `__no_type_check__`, for example.
    is_special = type(function) is FunctionType and (
        any(name.startswith("__") for name in plain(vars(function), dict))
        or function.__type_params__ != ()
    )
    if type(function) is not FunctionType or is_special:
        raise Untranslatable(f"a {type(function).__name__} is not a plain Python function")
    name, module = plain(function.__name__, str), Module(plain(function.__module__, str))
    if plain(function.__qualname__, str) != name:
        raise Untranslatable(f"{function.__qualname__} must be at the top level of a module")
    node = module.source.definitions.get(name)
    if not isinstance(node, ast.FunctionDef) or node.decorator_list or node.type_params:
        raise Untranslatable(
            f"{name} must be a plain function without decorators, with one definition "
            "at the top level of a module"
        )
    if module.names.get(name) is not function or not is_from_source(function, name, node, module):
        raise Untranslatable(f"{name}: Python runs different code than its source file")
    args = node.args
    # The program can add default values later, so the text alone is not enough.
    has_defaults = any(getattr(function, k) is not None for k in ("__defaults__", "__kwdefaults__"))
    if args.vararg or args.kwarg or args.defaults or any(args.kw_defaults) or has_defaults:
        raise Untranslatable(f"{name} uses defaults, *args or **kwargs")
    check_whole_body(node, function, module)
    return node


def is_from_source(function: Any, name: str, node: ast.stmt, module: Module) -> bool:
    """Return True if Python made this function from this statement of the file.

    Python also makes functions for a lazy type alias and for lazy annotations.
    """
    if type(function) is not FunctionType:
        return False
    code, decorators = function.__code__, getattr(node, "decorator_list", ())
    line = min(part.lineno for part in (node, *decorators))
    return (
        is_plain(code)
        and code in module.source.code
        and (code.co_qualname, code.co_firstlineno) == (name, line)
        and function.__globals__ is module.names
        and function.__builtins__ is vars(builtins)
        and (function.__closure__ is None or isinstance(node, ast.ClassDef))
        and all(has_no_names(cell.cell_contents) for cell in function.__closure__ or ())
    )


def has_no_names(namespace: Any) -> bool:
    """Return True if the names in the body of a class cannot change its annotations."""
    return all(name.startswith("__") for name in plain(namespace, dict))


def check_whole_body(node: ast.FunctionDef, function: Any, module: Module) -> None:
    """Reject code that changes how the whole function runs.

    The translation does not read unreachable code or the message of an `assert`. Python compiles
    them too, so for example a `global` or a `yield` in such a place changes the function.
    """
    code = function.__code__
    for part in ast.walk(node):
        for body in (getattr(part, "body", None), getattr(part, "orelse", None)):
            for statement, following in pairwise(body if isinstance(body, list) else ()):
                if stops(statement):
                    raise reject(following, module, "nothing runs this line. Remove it")
    if code.co_flags & SPECIAL:
        raise Untranslatable(f"{function.__qualname__} is a generator, so nothing runs it")
    local = module.inside(function).local
    for call in ast.walk(node):
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id in local:
            raise reject(call, module, "this calls a local name")


def stops(statement: ast.stmt) -> bool:
    """Return True if no path goes to the next statement."""
    match statement:
        case ast.Return() | ast.Continue():
            return True
        case ast.If(body=[*_, last], orelse=[*_, other]):
            return stops(last) and stops(other)
    return False


# --- Dataclasses -----------------------------------------------------------------------------


@fact
def class_node(cls: Any) -> ast.ClassDef:
    """Return the source of a frozen dataclass, if the source is all there is to it."""
    if type(cls) is not type:
        raise Untranslatable("a class must not have a metaclass")
    name, module = plain(cls.__name__, str), class_module(cls)
    if plain(cls.__qualname__, str) != name:
        raise Untranslatable(f"{cls.__qualname__} must be at the top level of a module")
    node = module.source.definitions.get(name)
    if not isinstance(node, ast.ClassDef) or module.names.get(name) is not cls:
        raise Untranslatable(f"{name} must have one definition, at the top level of its module")
    if node.bases or node.keywords or node.type_params:
        raise Untranslatable(f"{name} must not have base classes or other class arguments")
    subclasses: list[type] = type.__subclasses__(cast("type", cls))
    if subclasses:
        # Its objects are also valid values. They can skip `__post_init__`, or replace a field.
        other = plain(subclasses[0].__name__, str)
        raise Untranslatable(f"{name} has the subclass {other}, which can break its rules")
    options = dataclass_options(node, module)
    if not options.get("frozen") or not options.get("init", True) or not options.get("eq", True):
        raise Untranslatable(f"{name} must be frozen, and must not use init=False or eq=False")

    fields: list[str] = []
    methods: list[ast.FunctionDef] = []
    for item in node.body:
        match item:
            case ast.Expr(value=ast.Constant()):
                pass
            case ast.AnnAssign(target=ast.Name(id=field), value=None, simple=1):
                # For example, `__class__` cannot store a number, and `mro` has a default.
                if field.startswith("__") or hasattr(type, field):
                    raise Untranslatable(f"{name}: Python already uses the field name {field}")
                fields.append(field)
            case ast.FunctionDef(name="__post_init__", decorator_list=[], type_params=[]):
                if ast.unparse(item.args) != "self":
                    raise reject(item, module, "the only parameter must be `self`")
                methods.append(item)
            case _:
                raise reject(item, module, "only plain fields and __post_init__ are supported")
    if len(methods) > 1 or len(set(fields)) != len(fields):
        raise reject(node, module, "Python uses only the last definition of a name in a class")
    for statement in methods[0].body if methods else ():
        if not isinstance(statement, ast.Assert):
            raise reject(statement, module, "only `assert` is allowed in __post_init__")
        for part in ast.walk(statement.test):
            word = part.id if isinstance(part, ast.Name) else getattr(part, "attr", "")
            if word.startswith("__"):
                raise reject(part, module, "Python renames a private name inside a class")

    names = create_again(node, module, options)
    created = names[name]
    new, own = vars(created), plain(dict[str, Any](vars(cls)), dict)
    # The class can have its own `mro`.
    order: tuple[type, ...] = type.__dict__["__mro__"].__get__(cls)
    has_no_base = len(order) == 2 and order[0] is cls and order[1] is object
    twins = {id(created): cls, id(names): module.names}
    is_equal = has_no_base and new.keys() - TEXTS == own.keys() - TEXTS
    if not is_equal or not all(is_same(own[k], new[k], twins) for k in new.keys() - TEXTS):
        raise Untranslatable(f"{name}: Python uses a different class than its source file")
    ours, theirs = (getattr(part["__init__"], "__annotate__", None) for part in (own, new))
    if not is_same(ours, theirs, twins):
        raise Untranslatable(f"{name}: Python uses other types than the source file")
    if methods:
        check_whole_body(methods[0], own["__post_init__"], module)
        if not __debug__:
            raise Untranslatable(f"{name}: Python removes `assert` with the option -O")
    return node


def class_module(cls: type) -> Module:
    name = vars(cls).get("__module__")
    return Module(name if type(name) is str else "")


def class_asserts(cls: Any) -> tuple[Module, list[ast.expr]]:
    """Return the conditions that are true for each object of the class, and where they are."""
    methods = [item for item in class_node(cls).body if isinstance(item, ast.FunctionDef)]
    module = class_module(cls)
    if methods:
        module = module.inside(vars(cls)["__post_init__"])
    return module, [s.test for m in methods for s in m.body if isinstance(s, ast.Assert)]


def dataclass_options(node: ast.ClassDef, module: Module) -> dict[str, bool]:
    """Return the arguments of `@dataclass`. It must be the only decorator."""
    match node.decorator_list:
        case [ast.Call(func=function, args=[], keywords=keywords)] if (
            find(function, module) is dataclass
        ):
            options = {
                keyword.arg: keyword.value.value
                for keyword in keywords
                if keyword.arg
                and isinstance(keyword.value, ast.Constant)
                and isinstance(keyword.value.value, bool)
            }
            if len(options) == len(keywords):
                return options
    raise Untranslatable(f"{node.name} must have only the decorator @dataclass(frozen=True)")


def create_again(node: ast.ClassDef, module: Module, options: dict[str, bool]) -> dict[str, Any]:
    """Create the class from its source, and return it with its global names.

    A program can change a class after its creation, and py-fv compares the two.

    The annotations are left out, because they can contain any code. So this runs only
    `dataclass`, with the names of the fields.
    """
    copied = copy.deepcopy(node)
    for item in copied.body:
        if isinstance(item, ast.AnnAssign):
            item.annotation = ast.copy_location(ast.Constant(None), item.annotation)
        elif isinstance(item, ast.FunctionDef):
            item.returns = None
    decorator = copied.decorator_list[0]
    copied.decorator_list = [ast.copy_location(ast.Name("dataclass", ast.Load()), decorator)]
    future = [
        statement
        for statement in module.source.tree.body
        if isinstance(statement, ast.ImportFrom) and statement.module == "__future__"
    ]
    code = compile(ast.Module([*future, copied], []), OWN, "exec", dont_inherit=True)
    names: dict[str, Any] = {"__name__": module.name, "dataclass": dataclass(**options)}
    with one_proof() as proof:
        proof.compiled += all_code(code)
        proof.makes_class = True
        try:
            exec(code, names)
        finally:
            proof.makes_class = False
    return names


def is_same(value: Any, expected: Any, twins: dict[int, Any]) -> bool:
    """Compare a part of a class with the one that py-fv made. This runs no code of the project.

    `twins` gives the original for each object that py-fv had to make again.
    """
    if id(expected) in twins:
        return value is twins[id(expected)]
    if value is expected:
        return True
    if type(value) is not type(expected):
        return False

    def same(*keys: str) -> bool:
        return all(is_same(getattr(value, k), getattr(expected, k), twins) for k in keys)

    match expected:
        case FunctionType():
            parts = ("__defaults__", "__kwdefaults__", "__closure__", "__globals__", "__builtins__")
            return same("__code__", *parts, "__dict__", "__type_params__")
        case CellType():
            return same("cell_contents")
        case staticmethod():
            return same("__func__")
        case MemberDescriptorType() | GetSetDescriptorType():
            return same("__name__", "__objclass__")
        case type():
            # With slots, Python 3.12 keeps the first version of the class in `__setattr__`. The
            # subset has no assignment to a field, so nothing runs this method.
            return same("__module__", "__qualname__")
        case CodeType():
            return is_plain(value) and value == expected
        case str() | int():
            return bool(value == expected)
        case set() | frozenset():
            return all(type(item) is str for item in value) and value == expected
        case tuple() | list():
            pairs = zip(value, expected, strict=False)
            return len(value) == len(expected) and all(is_same(a, b, twins) for a, b in pairs)
        case dict():
            return list(plain(value, dict)) == list(expected) and all(
                is_same(value[key], expected[key], twins) for key in expected
            )
    # The options and the fields of a dataclass. `field_types` compares all types.
    slots = [key for key in getattr(type(expected), "__slots__", ()) if key != "type"]
    return bool(slots) and same(*slots)
