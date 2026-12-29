"""Find everything that a model without a proof uses.

For a proof, py-fv reads the meaning of each line. For a test, it does not. So it compares all files
that the import of the model loads. This is enough only if the model uses nothing else. A program
can read a file, a folder or another program in many ways, and a run shows only some of them. So the
rule here is about the text, and it knows only the parts of Python that cannot do this.
"""

import ast
import dis
import sys
from collections.abc import Iterator

from pyfv.snapshot import Tree, is_library, shown
from pyfv.source import Module, imports, package_of

# These modules calculate with their arguments. They do not open a file with a name, start a program
# or read the variables of the environment for the caller.
PURE = {"__future__", "abc", "annotated_types", "contextlib", "copy", "dataclasses", "enum"}
PURE |= {"functools", "keyword", "operator", "types", "typing", "typing_extensions", "warnings"}
PURE |= {"array", "bisect", "collections", "collections.abc", "graphlib", "heapq", "itertools"}
PURE |= {"cmath", "decimal", "fractions", "math", "numbers", "random", "statistics", "weakref"}
PURE |= {"calendar", "colorsys", "datetime", "ipaddress", "uuid", "zoneinfo"}
PURE |= {"difflib", "re", "string", "textwrap", "unicodedata"}
PURE |= {"base64", "binascii", "csv", "hashlib", "hmac", "html", "html.entities", "http", "json"}
PURE |= {"struct", "tomllib", "urllib", "urllib.parse", "zlib"}
# These names are always there, and they lead to other files or to other code.
IMPURE = {"__builtins__", "__import__", "__loader__", "__spec__", "breakpoint"}
IMPURE |= {"compile", "eval", "exec", "input", "open"}
LOADS = {"LOAD_GLOBAL", "LOAD_NAME", "LOAD_FROM_DICT_OR_GLOBALS"}

OUTSIDE = "The model uses parts that py-fv cannot compare. A person must look at them:"


def imported_with(reference: str) -> set[str]:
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
        if not is_from_library(name):
            module = Module(name)
            left += imports(ast.walk(module.source.tree), package_of(module))
    return found


def is_from_library(module: str) -> bool:
    path = Module(module).path
    return path is None or is_library(str(path))


def uses_outside(tree: Tree, modules: set[str]) -> tuple[str, ...]:
    """Describe what these modules use, and what is not a part of their own files."""
    found = {
        f"`{name}` in {shown(tree, path.resolve())}"
        for module in map(Module, modules)
        if (path := module.path) and not is_from_library(module.name)
        for name in names_outside(module)
    }
    return (OUTSIDE, *sorted(found)) if found else ()


def names_outside(module: Module) -> Iterator[str]:
    if module.path and module.path.suffix != ".py":
        yield module.name  # its meaning is not a text
    used = imports(ast.walk(module.source.tree), package_of(module))
    unknown = {name for name in used if not is_known(name)}
    yield from (name for name in unknown if name.rpartition(".")[0] not in unknown)
    for code in module.source.code:
        for instruction in dis.get_instructions(code):
            name = instruction.argval
            if instruction.opname in LOADS and name in IMPURE and not is_own(name, module):
                yield name


def is_known(name: str) -> bool:
    """Return True for a file that py-fv compares, for a pure module, and for a name in a module."""
    package, _, end = name.rpartition(".")
    if name not in sys.modules:  # an `import` that did not run is not a part of the comparison
        return end == "*" or end in Module(package).names
    module = Module(name)
    is_namespace = module.path is None and "__path__" in module.names  # it has no text
    return is_namespace or not is_from_library(name) or name in PURE


def is_own(name: str, module: Module) -> bool:
    """Return True if a module defines a function with the name of an impure one."""
    return not name.startswith("__") and name in module.names
