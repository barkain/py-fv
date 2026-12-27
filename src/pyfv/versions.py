"""Find the statements in different files that are about the same version of a function.

A report is about one version of all files. And a hash contains the text of each function that it
names. So a hash that is in two files connects the versions of its functions in these files.
"""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from pyfv.config import Case
from pyfv.reports import Proof
from pyfv.strict_json import require

type Place = Path | str | None  # a file, a hash, or the present program
type Version = tuple[Place, str]  # one function in this place

WRONG_FUNCTIONS = "its functions do not belong to its hashes"


class Content(NamedTuple):
    """What a hash is about. Only the hash of a program has the code and another hash."""

    code: str | None
    model: str
    rules: str | None
    specification: str | None = None

    @property
    def functions(self) -> tuple[str, ...]:
        return tuple(name for name in self[:3] if name is not None)


class Groups[T]:
    """Connect things that are the same. Everything in one group is then the same."""

    def __init__(self, known: Mapping[T, T] | None = None) -> None:
        self._next = dict(known or {})

    def first(self, thing: T) -> T:
        """Return one member of the group, and always the same one."""
        while (after := self._next.get(thing, thing)) != thing:
            self._next[thing] = self._next.get(after, after)  # the next search is shorter
            thing = after
        return thing

    def join(self, one: T, other: T) -> None:
        one, other = self.first(one), self.first(other)
        if one != other:
            self._next[one] = other

    def copy(self) -> "Groups[T]":
        return Groups(self._next)


@dataclass(frozen=True, slots=True)
class Versions:
    case: Case
    contents: dict[str, Content]  # each hash in a proof
    same: Groups[Version]
    signatures: Groups[Version]  # functions with the same parameters and the same type of result

    def is_present(self, place: Place, functions: Case | Content, *parts: str) -> bool:
        """Return True if these parts are the functions of the case, in their present version."""
        first = self.same.first
        found = [(getattr(functions, part), getattr(self.case, part)) for part in parts]
        return all(
            name == own and (own is None or first((place, own)) == first((None, own)))
            for name, own in found
        )

    def is_program(self, digest: str | None) -> bool:
        """Return True for a hash of the present code and model, also with other rules."""
        content = self.contents.get(digest or "")
        return content is not None and self.is_present(digest, content, "code", "model")

    def has_signature(self, place: Place, function: str) -> bool:
        """Return True if this function must have the signature of the present model."""
        first = self.signatures.first
        return first((place, function)) == first((None, self.case.model))


def versions_in(case: Case, present: Proof, proofs: Iterable[tuple[Path, Proof]]) -> Versions:
    """Connect all versions. Raise a FormError if two files do not agree on a hash."""
    known: list[tuple[Path | None, Proof]] = [(None, present), *proofs]
    contents, same = dict[str, Content](), Groups[Version]()
    for file, proof in known:
        for digest, content in contents_of(proof):
            check_content(file, contents.setdefault(digest, content), content)
            for name in content.functions:
                same.join((file, name), (digest, name))
    signatures = same.copy()
    for file, proof in known:
        if proof.report.checks or file is None:  # so both functions have the same signature
            signatures.join((file, proof.functions.code), (file, proof.functions.model))
    return Versions(case, contents, same, signatures)


def contents_of(proof: Proof) -> Iterator[tuple[str, Content]]:
    functions = proof.functions
    if proof.specification is not None:
        yield proof.specification, Content(None, functions.model, functions.rules)
    if proof.program is not None:
        names = functions.code, functions.model, functions.rules
        yield proof.program, Content(*names, proof.specification)


def check_content(file: Path | None, known: Content, content: Content) -> None:
    is_only_other = known[:3] == content[:3] and known != content
    reason = "this program has another specification" if is_only_other else WRONG_FUNCTIONS
    require(known == content, f"{file}: {reason}")


def check_saved(
    file: str, functions: Case, specification: str, program: str | None, versions: Versions
) -> None:
    """Compare the hashes of a saved input with the ones of all proofs.

    A person can renew an input for another model. Then its program is only history.
    """
    names = functions.code, functions.model, functions.rules
    model = Content(None, functions.model, functions.rules)
    check_content(Path(file), versions.contents.setdefault(specification, model), model)
    known = versions.contents.get(program or "")
    if known is not None:
        is_history = known.code is not None and known.specification != specification
        require(is_history or known[:3] == names, f"{file}: {WRONG_FUNCTIONS}")
