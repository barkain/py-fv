"""Read which inputs the model permits, for the generated tests.

This works in a process of the project, and it does not translate anything. So the model and the
code can use Python that the proof does not support. Only the types must have a known form: `int`
with or without limits, `bool`, `str`, and `Literal` with texts.
"""

from dataclasses import dataclass
from typing import Any, Literal, get_args, get_origin

from pyfv.config import Case, check_names, import_modules
from pyfv.isolation import Untranslatable, one_proof
from pyfv.outcome import is_text
from pyfv.proving import exact_type, parameters, require_equal_signatures
from pyfv.snapshot import Tree
from pyfv.source import load
from pyfv.witness import Parameter
from pyfv.worker import Digests, Places, digest_of, place_of


@dataclass(frozen=True, slots=True)
class Question:
    """A request for a process of the project."""

    number: str
    tree: Tree
    case: Case
    seconds: int


@dataclass(frozen=True, slots=True)
class Domain:
    parameters: tuple[Parameter, ...]  # of the model. The code must have the same ones
    result: Parameter
    files: Digests  # with the functions and their types
    functions: Places


def domain_of(question: Question) -> Domain:
    case = question.case
    check_names(question.tree.project)
    import_modules(question.tree.project, [name.partition(":")[0] for name in case.references])
    with one_proof() as proof:
        proof.names["str"] = str  # only here, because a proof does not support it
        code, model = load(case.code), load(case.model)
        require_equal_signatures(code, model)
        *found, result = [exact_parameter(*each) for each in parameters(model)]
    files = {name: digest_of(name) for name in proof.modules}
    functions = {name: place for name in (case.code, case.model) if (place := place_of(name))}
    return Domain(tuple(found), result, files, functions)


def exact_parameter(name: str, tp: Any, kind: Any) -> Parameter:
    """Describe a type completely, or stop. A part that nobody reads would change the inputs."""
    shown, way = (name, kind.name.lower()) if kind is not None else ("the result", "result")
    if tp is str:
        return Parameter(shown, "", way, "str")
    if get_origin(tp) is Literal:
        if not all(map(is_text, get_args(tp))):  # a report could not contain it
            raise Untranslatable(f"the type of {shown} contains a part of a character")
        return Parameter(shown, "", way, "str", choices=get_args(tp))
    found, limits = exact_type(tp)
    if found is None:
        raise Untranslatable(f"the generated tests do not support the type of {shown} yet")
    return Parameter(shown, "", way, found, limits)
