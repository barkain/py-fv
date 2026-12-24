"""Measure how much real Python code py-fv could read.

The script reads the syntax of public packages. It never imports or runs them. So it cannot know
everything, and it gives two limits for the share of functions that py-fv can read today:

- low: the function uses only features that py-fv supports completely
- high: it can also use features that py-fv supports in part, such as a class of another module

`corpus.json` pins each package with a URL and a hash. It has two parts:

- develop: we look at these packages to decide what to build next
- evaluate: we look only at the final share. The script never shows which features are missing.

Usage: python benchmarks/measure.py develop|evaluate
"""

import argparse
import ast
import builtins
import hashlib
import io
import json
import os
import urllib.request
import warnings
import zipfile
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

CORPUS = Path(__file__).with_name("corpus.json")
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "pyfv" / "corpus"
ENUM_BASES = {"Enum", "StrEnum", "IntEnum", "TextChoices", "IntegerChoices"}  # not Flag
SKIPPED = {"test", "tests", "testing", "migrations", "_vendor", "vendor", "node_modules"}

METHODS = "methods, properties and other classes"
TEXT = "`str`"
CALLS = "calls through a dot"
SEQUENCES = "`tuple`, `list`, `len`, `in`, index"
NONE = "`None` and `Optional`"
LOOPS = "all loops and comprehensions"
ENUMS = "enum classes"
SORTING = "`sorted`, and `min` or `max` of a sequence"
SYNTAX = "default arguments, `x: int = 1`, `:=`, `match`"
ERRORS = "`raise`, `try`, `assert`"
UNKNOWN = "unknown types, such as `Any`"
UNIONS = "`Union` and `isinstance`"
NUMBERS = "`float`, `Decimal`, `/`, `**`, `round`"
MAPPINGS = "`dict` and `set`"
DATES = "dates and times"
BYTES = "`bytes`"
EFFECTS = "side effects"  # not a goal for function models

STATEMENTS: dict[type[ast.AST], str] = {
    **dict.fromkeys((ast.While, ast.Break, ast.For, ast.ListComp, ast.SetComp), LOOPS),
    **dict.fromkeys((ast.DictComp, ast.GeneratorExp, ast.Lambda), LOOPS),
    **dict.fromkeys((ast.Try, ast.TryStar, ast.Raise, ast.Assert), ERRORS),
    **dict.fromkeys((ast.AnnAssign, ast.NamedExpr, ast.Match, ast.Starred), SYNTAX),
    **dict.fromkeys((ast.List, ast.Tuple, ast.Subscript, ast.In, ast.NotIn), SEQUENCES),
    **dict.fromkeys((ast.Dict, ast.Set), MAPPINGS),
    **dict.fromkeys((ast.Is, ast.IsNot), NONE),
    **dict.fromkeys((ast.Div, ast.Pow, ast.LShift, ast.RShift), NUMBERS),
    **dict.fromkeys((ast.BitAnd, ast.BitOr, ast.BitXor, ast.MatMult, ast.Invert), NUMBERS),
    **dict.fromkeys((ast.With, ast.Global, ast.Nonlocal, ast.Delete, ast.Import), EFFECTS),
    **dict.fromkeys((ast.ImportFrom, ast.Yield, ast.YieldFrom, ast.Await, ast.ClassDef), EFFECTS),
    **dict.fromkeys((ast.AsyncFor, ast.AsyncWith), EFFECTS),
    **dict.fromkeys((ast.FunctionDef, ast.AsyncFunctionDef), METHODS),
    ast.JoinedStr: TEXT,
}
BUILTINS = {
    **dict.fromkeys(("len", "list", "tuple", "reversed"), SEQUENCES),
    **dict.fromkeys(("sum", "any", "all", "range", "enumerate", "zip", "map"), LOOPS),
    **dict.fromkeys(("filter", "next", "iter"), LOOPS),
    "sorted": SORTING,
    **dict.fromkeys(("float", "round", "abs", "int", "divmod", "pow", "complex"), NUMBERS),
    **dict.fromkeys(("dict", "set", "frozenset"), MAPPINGS),
    **dict.fromkeys(("str", "repr", "chr", "ord", "format"), TEXT),
    **dict.fromkeys(("isinstance", "issubclass", "type"), UNIONS),
    **dict.fromkeys(("getattr", "hasattr", "callable", "vars", "dir", "hash", "id"), UNKNOWN),
    **dict.fromkeys(("print", "open", "setattr", "delattr", "exec", "eval", "input"), EFFECTS),
    **dict.fromkeys(("super", "object", "property"), METHODS),
    **dict.fromkeys(("bytes", "bytearray", "memoryview"), BYTES),
}
TYPES = {
    **dict.fromkeys(("list", "List", "Sequence", "Iterable", "Collection", "Iterator"), SEQUENCES),
    **dict.fromkeys(("tuple", "Tuple"), SEQUENCES),
    **dict.fromkeys(("dict", "Dict", "Mapping", "MutableMapping", "defaultdict"), MAPPINGS),
    **dict.fromkeys(("set", "Set", "frozenset", "FrozenSet", "AbstractSet"), MAPPINGS),
    **dict.fromkeys(("float", "Decimal", "Fraction", "complex", "Number"), NUMBERS),
    **dict.fromkeys(("date", "datetime", "time", "timedelta", "tzinfo"), DATES),
    **dict.fromkeys(("Any", "object", "Callable", "TypeVar", "Self", "type", "Type"), UNKNOWN),
    **dict.fromkeys(("bytes", "bytearray", "memoryview"), BYTES),
    "str": TEXT,
}


@dataclass(frozen=True, slots=True)
class Package:
    name: str
    version: str
    url: str
    sha256: str
    corpus: str

    def files(self) -> Iterator[bytes]:
        """Return the content of the Python files. A wrong hash is an error."""
        path = CACHE / f"{self.sha256}.whl"
        if not path.exists():
            CACHE.mkdir(parents=True, exist_ok=True)
            with urllib.request.urlopen(self.url, timeout=60) as response:
                path.write_bytes(response.read())
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != self.sha256:
            path.unlink()
            raise SystemExit(f"{self.name} {self.version} does not have the expected hash")
        with zipfile.ZipFile(io.BytesIO(content)) as wheel:
            for name in sorted(wheel.namelist()):
                if name.endswith(".py") and SKIPPED.isdisjoint(name.split("/")):
                    yield wheel.read(name)


@dataclass(frozen=True, slots=True)
class Needs:
    """What a function needs in addition to the features that py-fv supports completely."""

    missing: frozenset[str]
    partial: frozenset[str]  # py-fv supports a part, and the syntax does not show which one

    @property
    def everything(self) -> frozenset[str]:
        return self.missing | self.partial


def analyse(package: Package) -> tuple[str, int, list[Needs]]:
    """Return the number of functions, and the needs of each typed function with logic."""
    warnings.simplefilter("ignore")
    total, found, trees = 0, list[Needs](), list[ast.Module]()
    for content in package.files():
        with suppress(SyntaxError, ValueError):  # for example, a template
            trees.append(ast.parse(content))
    enums = {n.name for tree in trees for n in classes(tree) if is_enum(n)}
    for tree in trees:
        known = Classes({n.name for n in classes(tree) if is_record(n)}, enums)
        for function, is_method in functions(tree.body, False):
            total += 1
            if is_typed(function, is_method) and has_logic(function):
                found.append(needs(function, is_method, known))
    return package.name, total, found


type Function = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True, slots=True)
class Classes:
    """The names of classes with a meaning for py-fv."""

    records: set[str]  # in the same file
    enums: set[str]  # in the same package


def classes(tree: ast.Module) -> Iterator[ast.ClassDef]:
    return (node for node in ast.walk(tree) if isinstance(node, ast.ClassDef))


def functions(body: list[ast.stmt], in_class: bool) -> Iterator[tuple[Function, bool]]:
    for node in body:
        match node:
            case ast.FunctionDef() | ast.AsyncFunctionDef():
                yield node, in_class
            case ast.ClassDef():
                yield from functions(node.body, True)
            case ast.If() | ast.Try():
                yield from functions(node.body, in_class)


def parameters(function: Function, is_method: bool) -> list[ast.arg]:
    args = function.args
    every = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    is_static = any(ast.unparse(d) == "staticmethod" for d in function.decorator_list)
    return every[1:] if is_method and not is_static else every


def is_typed(function: Function, is_method: bool) -> bool:
    annotations = [a.annotation for a in parameters(function, is_method)]
    return function.returns is not None and all(annotations)


def has_logic(function: Function) -> bool:
    """Return True if the function has a result, and a decision or arithmetic."""
    nodes = [node for statement in function.body for node in ast.walk(statement)]
    logic = (ast.If, ast.IfExp, ast.Match, ast.Compare, ast.BinOp, ast.BoolOp)
    has_result = any(isinstance(n, ast.Return) and n.value is not None for n in nodes)
    return has_result and any(isinstance(n, logic) for n in nodes)


def is_record(node: ast.ClassDef) -> bool:
    """Return True for a frozen dataclass without base classes. py-fv supports most of these."""
    options = " ".join(map(ast.unparse, node.decorator_list))
    return "dataclass(" in options and "frozen=True" in options and not node.bases


def is_enum(node: ast.ClassDef) -> bool:
    return any(ast.unparse(base).rpartition(".")[2] in ENUM_BASES for base in node.bases)


def needs(function: Function, is_method: bool, known: Classes) -> Needs:
    missing, partial = set[str](), set[str]()
    args = function.args
    if is_method or function.decorator_list:
        missing.add(METHODS)
    if isinstance(function, ast.AsyncFunctionDef):
        missing.add(EFFECTS)
    if args.vararg or args.kwarg or args.defaults or any(args.kw_defaults):
        missing.add(SYNTAX)
    for annotation in [a.annotation for a in parameters(function, is_method)] + [function.returns]:
        read_type(annotation, known, missing, partial)
    names = {a.arg for a in parameters(function, is_method)}
    for node in (node for statement in function.body for node in ast.walk(statement)):
        read_node(node, names, known, missing, partial)
    return Needs(frozenset(missing), frozenset(partial - missing))


def read_type(node: ast.expr | None, known: Classes, missing: set[str], partial: set[str]) -> None:
    """Add the features that a type needs."""
    match node:
        case ast.Constant(value=None):
            missing.add(NONE)
        case ast.Constant(value=str() as text):
            try:
                read_type(ast.parse(text.strip(), mode="eval").body, known, missing, partial)
            except SyntaxError:
                missing.add(UNKNOWN)
        case ast.BinOp(left=left, op=ast.BitOr(), right=right):
            is_none = [isinstance(p, ast.Constant) and p.value is None for p in (left, right)]
            if not any(is_none):
                missing.add(UNIONS)
            read_type(left, known, missing, partial)
            read_type(right, known, missing, partial)
        case ast.Subscript(value=value, slice=part):
            name = ast.unparse(value).rpartition(".")[2]
            parts = part.elts if isinstance(part, ast.Tuple) else [part]
            if name == "Literal":
                return
            if name in ("Optional", "Union"):
                missing.add(NONE if name == "Optional" else UNIONS)
            elif name in ("tuple", "Tuple") and parts and ast.unparse(parts[-1]) == "...":
                partial.add(SEQUENCES)
                parts = parts[:-1]
            elif name != "Annotated":
                missing.add(TYPES.get(name, UNKNOWN))
            for item in parts[:1] if name == "Annotated" else parts:
                if name != "Callable":
                    read_type(item, known, missing, partial)
        case ast.Name() | ast.Attribute():
            name = ast.unparse(node).rpartition(".")[2]
            if name in TYPES:
                missing.add(TYPES[name])
            elif name in known.enums:
                missing.add(ENUMS)
            elif name not in ("int", "bool") and name not in known.records:
                partial.add(METHODS)  # a class of another place: a frozen dataclass or not
        case _:
            missing.add(UNKNOWN)


def read_node(
    node: ast.AST, names: set[str], known: Classes, missing: set[str], partial: set[str]
) -> None:
    """Add the features that one node of a function body needs."""
    match node:
        case ast.Name(id=name) | ast.Attribute(attr=name, ctx=ast.Load()) if name in known.enums:
            missing.add(ENUMS)
        case ast.For(iter=ast.Name(id=name), orelse=[]) if name in names:
            partial.add(LOOPS)
        case ast.List(ctx=ast.Store()) | ast.Tuple(ctx=ast.Store()):
            missing.add(SEQUENCES)
        case ast.Attribute(ctx=ast.Store()) | ast.Subscript(ctx=ast.Store()):
            missing.add(EFFECTS)
        case ast.Expr(value=ast.Call()):
            missing.add(EFFECTS)  # a call without a use of its result
        case ast.Call(func=ast.Attribute()):
            partial.add(CALLS)  # `module.function()` or a method
        case ast.Call(func=ast.Name(id="min" | "max"), args=args, keywords=keywords):
            if len(args) != 2 or keywords:
                missing.add(SORTING)
        case ast.Call(func=ast.Name(id=name)):
            if name in BUILTINS:
                missing.add(BUILTINS[name])
            elif isinstance(getattr(builtins, name, None), type):
                missing.add(ERRORS)
            elif hasattr(builtins, name):
                missing.add(UNKNOWN)
        case ast.Constant(value=None):
            missing.add(NONE)
        case ast.Constant(value=float() | complex()):
            missing.add(NUMBERS)
        case ast.Constant(value=bytes()):
            missing.add(BYTES)
        case _ if type(node) in STATEMENTS:
            missing.add(STATEMENTS[type(node)])


# --- Report ----------------------------------------------------------------------------------


def share(groups: dict[str, list[Needs]], ready: frozenset[str], with_partial: bool) -> float:
    """Return the share of functions that need only `ready`. Each package has the same weight."""
    shares = [
        sum((n.missing if with_partial else n.everything) <= ready for n in items) / len(items)
        for items in groups.values()
    ]
    return 100 * sum(shares) / len(shares)


def best_order(groups: dict[str, list[Needs]]) -> Iterator[tuple[str, float]]:
    """Choose the feature that completes most functions. A function with few gaps counts more."""
    ready: frozenset[str] = frozenset()
    while True:
        score: dict[str, float] = {}
        for items in groups.values():
            for gap in (n.everything - ready for n in items):
                for feature in gap:
                    score[feature] = score.get(feature, 0) + 1 / len(gap) ** 4 / len(items)
        if not score:
            return
        best = max(sorted(score), key=lambda feature: score[feature])
        ready |= {best}
        yield best, share(groups, ready, False)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("corpus", choices=["develop", "evaluate"])
    corpus = parser.parse_args().corpus
    pins = [Package(**item) for item in json.loads(CORPUS.read_text())]
    with ProcessPoolExecutor(min(4, os.cpu_count() or 1)) as pool:
        results = list(pool.map(analyse, [pin for pin in pins if pin.corpus == corpus]))
    typed = {name: items for name, _, items in results if items}
    pure = {
        name: rest
        for name, items in typed.items()
        if (rest := [n for n in items if EFFECTS not in n.everything])
    }
    print(f"{len(results)} packages, {sum(total for _, total, _ in results)} functions\n")
    print("| Typed functions with a result and with logic | Number | py-fv can read |")
    print("| --- | --- | --- |")
    for label, groups in (("All", typed), ("Without side effects", pure)):
        low, high = (share(groups, frozenset(), partial) for partial in (False, True))
        number = sum(map(len, groups.values()))
        print(f"| {label} | {number:,} | {low:.2f}% to {high:.2f}% |")
    if corpus == "develop":
        print("\n| Order | Feature | Share without side effects |\n| --- | --- | --- |")
        for i, (feature, value) in enumerate(best_order(pure), 1):
            print(f"| {i} | {feature} | {value:.0f}% |")


if __name__ == "__main__":
    main()
