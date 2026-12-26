"""Run a process of the project with limits. Only `--replay` uses this.

A function of the project can run without an end, start other programs, or write without a limit.
The limits stop mistakes. They do not stop a program that wants to do damage.
"""

import os
import signal
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import IO

SECONDS = 30  # for one process, with the import of the project
MEMORY = 4 * 2**30  # bytes of address space. Only Linux enforces it
LARGEST_FILE = 10 * 2**20  # bytes, also for the output of the project
SHOWN = 2_000  # the last characters of the output


# --- In the process of the checker -----------------------------------------------------------


def run_limited(
    command: list[str], folder: Path, variables: dict[str, str], seconds: int, *, show: bool
) -> tuple[int | None, str]:
    """Run a command, and stop everything that it started.

    Return its exit code and the last part of its output. The exit code is None after the time.
    """
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(
            command,
            cwd=folder,
            env=variables,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            start_new_session=True,
        )
        try:
            status = process.wait(seconds)
        except subprocess.TimeoutExpired:
            status = None
        finally:
            stop(process)
            text = last_part(output)
            if show and text:
                print(text, file=sys.stderr)
    return status, text


def stop(process: subprocess.Popen[bytes]) -> None:
    """Stop the process, and the programs that the project started and left behind."""
    with suppress(ProcessLookupError, PermissionError):  # macOS: only finished processes are left
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def last_part(output: IO[bytes]) -> str:
    size = output.seek(0, os.SEEK_END)
    output.seek(max(0, size - SHOWN))
    return output.read().decode(errors="replace").strip()


# --- In the process of the project -----------------------------------------------------------


def limit_resources(seconds: int) -> None:
    """Set limits that the project cannot remove. The checker stops the process after its time."""
    import resource  # Windows does not have it, and the checker reads this file too

    limits = {resource.RLIMIT_FSIZE: LARGEST_FILE, resource.RLIMIT_CORE: 0}
    # This stops the process if nobody waits for it any more. Several threads need more.
    limits[resource.RLIMIT_CPU] = (seconds + 5) * (os.cpu_count() or 1)
    if sys.platform == "linux":
        limits[resource.RLIMIT_AS] = MEMORY
    for kind, limit in limits.items():
        _, most = resource.getrlimit(kind)
        limit = limit if most == resource.RLIM_INFINITY else min(limit, most)
        resource.setrlimit(kind, (limit, limit))
