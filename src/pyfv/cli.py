"""Start the checker in a clean Python process.

The checker must never import a file of the checked project. But Python looks for a module first in
the current folder and in the folders of PYTHONPATH. So a file of the project, such as
`tomllib.py`, could take the place of a standard module. The checker thus runs in the isolated mode
of Python, which ignores these folders.

This file uses only modules that are a part of the interpreter itself.
"""

import os
import sys

# Load exactly this copy of py-fv, and not another one that is installed. The exit code 1 has
# another meaning, so an unexpected error gives the exit code 2.
START = """
import sys
def show(*error):
    sys.__excepthook__(*error)
    sys.stderr.flush()
    __import__("os")._exit(2)
sys.excepthook = show
sys.path[:] = {path!r} or [*sys.path, *{folders!r}]
from importlib.util import module_from_spec, spec_from_file_location
spec = spec_from_file_location("pyfv", {file!r})
sys.modules["pyfv"] = module_from_spec(spec)
spec.loader.exec_module(sys.modules["pyfv"])
from pyfv.{module} import main
raise SystemExit(main(*{arguments!r}))
"""


def options_of(command: list[str]) -> list[str]:
    """Return the options of Python in a command line.

    The project can see each of them, so its process needs the same ones. Some of them are not in
    `sys.flags`, for example `-u`.
    """
    found, rest = [], iter(command[1:])
    for text in rest:
        if not text.startswith("-") or text in ("-", "--"):
            break
        found.append(text)
        if text.startswith("--"):  # `--check-hash-based-pycs` has a value
            found.append(next(rest))
            continue
        for place, letter in enumerate(text[1:], 1):
            if letter in "cm":  # the program follows
                found[-1:] = [text[:place]] if place > 1 else []
                return found
            if letter in "WX":  # the value is the rest of this text, or the next one
                found += [] if text[place + 1 :] else [next(rest)]
                break
    return found


def folders() -> list[str]:
    """Return the folders of py-fv and its libraries.

    The isolated mode finds installed packages. But the libraries can also be in PYTHONPATH.
    """
    found = [os.path.dirname(os.path.dirname(os.path.abspath(__file__)))]
    for name in ("z3", "cvc5", "annotated_types"):
        places = (os.path.abspath(folder) for folder in sys.path if type(folder) is str)
        with_library = (p for p in places if os.path.isfile(os.path.join(p, name, "__init__.py")))
        found += [folder for folder in [next(with_library, "")] if folder and folder not in found]
    return found


def program(module: str, *arguments: object, path: list[str] | None = None) -> str:
    """Return a program that calls `main` of a module of py-fv with these arguments.

    `path` is the search path for the libraries of py-fv. The isolated mode has its own one.
    """
    file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "__init__.py")
    return START.format(path=path, folders=folders(), file=file, module=module, arguments=arguments)


def main(argv: list[str] | None = None) -> int:
    if sys.flags.inspect:
        print("py-fv does not support the option -i of Python", file=sys.stderr)
        return 2
    options = options_of(sys.orig_argv)
    arguments = sys.argv[1:] if argv is None else argv
    code = program("checker", arguments, sys.path, options)
    command = [sys.executable, *options, "-I", "-c", code]
    sys.stdout.flush()
    if argv is None and os.name == "posix":  # then a signal, such as SIGTERM, stops the checker
        os.execv(sys.executable, command)
    status = os.spawnv(os.P_WAIT, sys.executable, command)
    return status if status >= 0 else 2  # a signal stopped the checker


if __name__ == "__main__":
    raise SystemExit(main())
