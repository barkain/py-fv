"""Ask cvc5 in a process of its own.

cvc5 can work much longer than its time limit. Only the end of its process stops it always.
"""

import json
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import suppress
from threading import Timer

from pyfv.cli import program

EXTRA_TIME = 5  # seconds, to start the process and to read a long problem


def ask(problems: Sequence[str], timeout_ms: int) -> Iterator[str]:
    """Return the output of cvc5 for each SMT-LIB problem, or an empty text without an answer.

    One process solves all problems, because it needs time to start. If it stops, or if a problem
    takes too long, then a new process continues with the next problem.
    """
    rest = list(enumerate(problems))
    command = [sys.executable, "-I", "-c", program("second", timeout_ms)]
    pipe, seconds = subprocess.PIPE, timeout_ms / 1000 + EXTRA_TIME
    while rest:
        with subprocess.Popen(command, stdin=pipe, stdout=pipe, stderr=subprocess.DEVNULL) as run:
            try:
                assert run.stdin and run.stdout
                with suppress(BrokenPipeError), run.stdin:
                    run.stdin.write(json.dumps(rest).encode())
                is_correct = True
                while rest and is_correct:
                    limit = Timer(seconds, run.kill)
                    limit.start()
                    line = run.stdout.readline()
                    limit.cancel()
                    number, _ = rest.pop(0)
                    text = read_answer(line, number)
                    is_correct = text is not None
                    yield text or ""
            finally:
                run.kill()


def read_answer(line: bytes, number: int) -> str | None:
    """Return the text of an answer. Without its number, it could belong to another problem."""
    with suppress(ValueError, TypeError):
        found, text = json.loads(line)
        if found == number and type(text) is str:
            return text
    return None


def main(timeout_ms: int) -> int:
    for number, problem in json.loads(sys.stdin.buffer.read()):
        print(json.dumps([number, answer(problem, timeout_ms)]), flush=True)
    return 0


def answer(problem: str, timeout_ms: int) -> str:
    import cvc5  # noqa: PLC0415  # the process that asks does not need it

    solver = cvc5.Solver(cvc5.TermManager())
    solver.setLogic("ALL")
    solver.setOption("tlimit-per", str(timeout_ms))
    parser = cvc5.InputParser(solver)
    parser.setStringInput(cvc5.InputLanguage.SMT_LIB_2_6, problem, "goal")
    symbols = parser.getSymbolManager()
    output: list[str] = []
    try:
        while not (command := parser.nextCommand()).isNull():
            output += [str(command.invoke(solver, symbols)).strip()]
    except RuntimeError:  # cvc5 could not read the problem
        return ""
    return " ".join(filter(None, output))
