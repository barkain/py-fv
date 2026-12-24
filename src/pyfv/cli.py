"""Start the checker in a clean Python process.

The checker must never import a file of the checked project. But Python looks for a module first in
the current folder and in the folders of PYTHONPATH. So a file of the project, such as
`tomllib.py`, could take the place of a standard module. The checker thus runs in the isolated mode
of Python, which ignores these folders.

This file uses only modules that are a part of the interpreter itself.
"""

import os
import sys

# Load exactly this copy of py-fv, and not another one that is installed.
START = """
import sys
sys.path[:] = {path!r} or [*sys.path, {parent!r}]
from importlib.util import module_from_spec, spec_from_file_location
spec = spec_from_file_location("pyfv", {file!r})
sys.modules["pyfv"] = module_from_spec(spec)
spec.loader.exec_module(sys.modules["pyfv"])
from pyfv.{module} import main
raise SystemExit(main(*{arguments!r}))
"""


def program(module: str, *arguments: object, path: list[str] | None = None) -> str:
    """Return a program that calls `main` of a module of py-fv with these arguments.

    `path` is the search path for the libraries of py-fv. The isolated mode has its own one.
    """
    package = os.path.dirname(os.path.abspath(__file__))
    file, parent = os.path.join(package, "__init__.py"), os.path.dirname(package)
    return START.format(path=path, parent=parent, file=file, module=module, arguments=arguments)


def main(argv: list[str] | None = None) -> int:
    options = ["-O"] * sys.flags.optimize
    options += [f"-W{option}" for option in sys.warnoptions]
    options += [f"-X{k}" if v is True else f"-X{k}={v}" for k, v in sys._xoptions.items()]
    arguments = sys.argv[1:] if argv is None else argv
    code = program("checker", arguments, sys.path, options)
    command = [sys.executable, *options, "-I", "-c", code]
    sys.stdout.flush()
    status = os.spawnv(os.P_WAIT, sys.executable, command)
    return status if status >= 0 else 2  # a signal stopped the checker


if __name__ == "__main__":
    raise SystemExit(main())
