"""List the project files that a module depends on, with a hash of each.

This runs in its own process: `python -P -m pyfv.snapshot PROJECT MODULE...`. It imports the
modules, so it sees the files that Python really uses, also if a new file hides an old one.
"""

import ast
import hashlib
import importlib
import json
import subprocess
import sys
from pathlib import Path

type Snapshot = dict[str, tuple[str, str]]  # module name -> (path in the project, hash)


def fingerprint(path: Path) -> str:
    """Hash a file. Comments and formatting do not change the hash of Python code."""
    content = path.read_bytes()
    if path.suffix == ".py":
        content = ast.dump(ast.parse(content)).encode()
    return hashlib.sha256(content).hexdigest()


def take(project: Path, modules: list[str]) -> Snapshot:
    command = [sys.executable, "-P", "-B", "-m", "pyfv.snapshot", str(project), *modules]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        reason = (result.stderr.strip().splitlines() or ["unknown error"])[-1]
        raise RuntimeError(f"cannot import {', '.join(modules)}: {reason}")
    loaded = json.loads(result.stdout.splitlines()[-1])
    return {name: (path, digest) for name, (path, digest) in loaded.items()}


def main() -> None:
    project = Path(sys.argv[1]).resolve()
    sys.path.insert(0, str(project))
    for module in sys.argv[2:]:
        importlib.import_module(module)
    files = {
        name: Path(file).resolve()
        for name, module in list(sys.modules.items())
        if name != "__main__" and (file := getattr(module, "__file__", None))
    }
    found = {
        name: (str(path.relative_to(project)), fingerprint(path))
        for name, path in files.items()
        if path.is_relative_to(project) and "site-packages" not in path.parts
    }
    print(json.dumps(found))


if __name__ == "__main__":
    main()
