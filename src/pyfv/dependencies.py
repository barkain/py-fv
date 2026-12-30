"""Find everything that a model without a proof uses.

For a proof, py-fv reads the meaning of each line. For a test, it does not. So it compares all files
that the import of the model loads. This is enough only if the model uses nothing else. A program
can read a file, a folder or another program in many ways, and a run shows only some of them. So the
rule here is about the text, and it knows only the parts of Python that cannot do this.
"""

import ast
import dis
import re
import sys
from collections.abc import Iterator
from pathlib import Path

from pyfv.snapshot import Tree, is_library, shown
from pyfv.source import Module, imports, package_of

# These modules calculate with their arguments. They do not open a file with a name, start a program
# or read the variables of the environment for the caller.
PURE = {"__future__", "abc", "annotated_types", "contextlib", "copy", "dataclasses", "enum"}
PURE |= {"functools", "keyword", "operator", "types", "typing", "typing_extensions"}
PURE |= {"array", "bisect", "collections", "collections.abc", "graphlib", "heapq", "itertools"}
PURE |= {"cmath", "decimal", "fractions", "math", "numbers", "random", "statistics", "weakref"}
PURE |= {"calendar", "colorsys", "datetime", "ipaddress", "uuid"}
PURE |= {"difflib", "re", "string", "textwrap", "unicodedata"}
PURE |= {"base64", "binascii", "csv", "hashlib", "hmac", "html", "html.entities", "http", "json"}
PURE |= {"struct", "tomllib", "urllib", "urllib.parse", "zlib"}
# These names are always there, and they lead to other files or to other code.
IMPURE = {"__builtins__", "__import__", "__loader__", "__spec__", "breakpoint"}
IMPURE |= {"compile", "copyright", "credits", "eval", "exec", "help", "input", "license", "open"}
LOADS = {"LOAD_GLOBAL", "LOAD_NAME", "LOAD_FROM_DICT_OR_GLOBALS"}
# These parts of the pure modules use a folder with a name, or run the text of a type as code. A
# program can also find them with a text, so each place with one of these words counts.
IMPURE_WORDS = {"chdir", "ForwardRef", "evaluate_forward_ref", "get_annotations", "get_type_hints"}
IMPURE_WORDS |= {"singledispatch", "singledispatchmethod"}

OUTSIDE = "The model uses parts that py-fv cannot compare. A person must look at them:"


def imported_with(tree: Tree, reference: str) -> set[str]:
    """Return the module of a function, and all loaded modules that it imports.

    An `import` in a function counts too. Python also runs each package of a module.
    """
    found, left = set[str](), [reference.partition(":")[0]]
    while left:
        name = left.pop()
        if name in found or name not in sys.modules:
            continue
        found.add(name)
        left.append(name.rpartition(".")[0])
        if not is_from_library(tree, name):
            module = Module(name)
            for statement in ast.walk(module.source.tree):
                left += imports_of(tree, statement, module)
    return found


def imports_of(tree: Tree, statement: ast.AST, module: Module) -> set[str]:
    """Return what a statement imports. `from package import *` loads each part in `__all__`."""
    found = imports([statement], package_of(module))
    for name in [name for name in found if name.endswith(".*")]:
        package = name.removesuffix(".*")
        parts = Module(package).names.get("__all__", [])
        if not is_from_library(tree, package) and type(parts) in (list, tuple):
            found.remove(name)
            found |= {f"{package}.{part}" for part in parts}
    return found


def is_from_library(tree: Tree, module: str) -> bool:
    path = Module(module).path
    return path is None or is_library(str(path), tree)


def uses_outside(tree: Tree, modules: set[str]) -> tuple[str, ...]:
    """Describe what these modules use, and what is not a part of their own files."""
    found = {f"{file} takes the place of a Python module" for file in python_files(tree)}
    found |= {
        f"`{name}` in {shown(tree, path.resolve())}"
        for module in map(Module, modules)
        if (path := module.path) and not is_from_library(tree, module.name)
        for name in names_outside(tree, module)
    }
    return (OUTSIDE, *sorted(found)) if found else ()


def names_outside(tree: Tree, module: Module) -> Iterator[str]:
    if module.path and module.path.suffix != ".py":
        yield module.name  # its meaning is not a text
    unknown = {
        name
        for statement in ast.walk(module.source.tree)
        for name in imports_of(tree, statement, module)
        if not is_known(tree, name) and not is_name(name, statement)
    }
    yield from (name for name in unknown if name.rpartition(".")[0] not in unknown)
    yield from IMPURE_WORDS & {*re.findall(r"\w+", ast.unparse(module.source.tree))}
    for code in module.source.code:
        for instruction in dis.get_instructions(code):
            name = instruction.argval
            # A module can define a function with the same name, but the lines before it still use
            # the one of Python. So the name always counts.
            if instruction.opname in LOADS and name in IMPURE:
                yield name


def is_known(tree: Tree, module: str) -> bool:
    """Return True for a pure module, and for a module that py-fv compares."""
    if module not in sys.modules:  # an `import` that did not run is not a part of the comparison
        return False
    found = Module(module)
    is_namespace = found.path is None and "__path__" in found.names  # it has no text
    return is_namespace or not is_from_library(tree, module) or module in PURE


def is_name(imported: str, statement: ast.AST) -> bool:
    """Return True for `from module import name`, if the name is not a module.

    `import package.part` loads a file, also if the package already has another value with this
    name.
    """
    package, _, end = imported.rpartition(".")
    is_from = isinstance(statement, ast.ImportFrom) and imported not in sys.modules
    return is_from and end in Module(package).names


def python_files(tree: Tree) -> Iterator[str]:
    """Return the files of the project that take the place of a module of Python.

    A pure module can import such a file too, and it can do this later in a call. py-fv has already
    loaded many modules, and `importlib.util.find_spec` finds only these. So ask each finder.
    """
    finders = [find for hook in sys.meta_path if (find := getattr(hook, "find_spec", None))]
    for name in sys.stdlib_module_names:
        found = next((spec for find in finders if (spec := find(name, None))), None)
        file = found.origin if found and found.has_location else None
        if file and not is_library(file, tree):
            yield shown(tree, Path(file).resolve())
