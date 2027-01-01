"""Translate a small, typed subset of Python into z3 terms.

The translation reads source code and never runs the function. Everything outside the
subset raises `Untranslatable`, so unsupported code can never pass by accident.
"""

import ast
import typing
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

import z3
from annotated_types import Ge, Gt, Le, Lt

from pyfv.annotations import (
    field_types,
    function_types,
    is_none,
    is_record,
    item_type,
    other_than_none,
    signature,
)
from pyfv.constants import Constant, Member, is_enum, is_global, members_of, read_constant
from pyfv.isolation import Untranslatable, count_steps, fact, state
from pyfv.source import (
    Module,
    class_asserts,
    find,
    function_node,
    location,
    object_of,
    reject,
)

type Term = Any  # a z3 expression; z3 has no type stubs
type Value = Term | Record | Maybe
type Env = dict[str, Value]


@dataclass(frozen=True, slots=True)
class Record:
    """A symbolic instance of a frozen dataclass."""

    cls: type
    fields: dict[str, Value]


@dataclass(frozen=True, slots=True)
class Maybe:
    """A symbolic value of the type `X | None`."""

    is_none: Term
    # If `is_none` is true, then this value has no meaning, and nobody may use it. It is None if
    # no path gives another value than None.
    value: Term | Record | None


class Origin(Enum):
    """Where a rule about a value comes from. This decides if a proof may assume it."""

    TYPE = "type"  # a type annotation: the callers of the proved function respect it
    ASSERT = "assert"  # Python runs it: if it is false, the value does not exist
    INNER = "inner"  # a type annotation used inside an `assert`: nobody checks it


@dataclass(frozen=True, slots=True)
class Rule:
    """Something that a type promises about a value.

    Every rule is a goal for the code that creates the value. For a value that already exists,
    a rule can be assumed, except an INNER rule: that one stays a goal.
    """

    name: str
    claim: Term
    origin: Origin

    @property
    def assumable(self) -> bool:
        return self.origin is not Origin.INNER


@dataclass(frozen=True, slots=True)
class Goal:
    """A claim that must hold whenever all the premises hold."""

    name: str
    where: str
    premises: tuple[Term, ...]
    claim: Term
    origin: Origin = Origin.INNER
    is_inside_loop: bool = False  # it starts from any loop totals, also from impossible ones
    is_result: bool = False  # it compares the results of the code and the model
    path: tuple[str, ...] = ()  # the field of the result that it compares, or the complete result

    @property
    def formula(self) -> Term:
        # SMT-LIB has no `and` without operands.
        return z3.Implies(z3.And(*self.premises), self.claim) if self.premises else self.claim


@dataclass(frozen=True, slots=True)
class Outcome:
    """One path through a block: how it ends, and the conditions that lead there."""

    kind: str  # "next", "continue" or "return"
    env: Env
    value: Value | None
    conditions: tuple[Term, ...] = ()


# The value of a name that has a value only on some paths. In Python, a use of it can be an error.
MISSING = object()


@dataclass(frozen=True, slots=True)
class Loop:
    """A function of the form: setup, one `for` over a tuple parameter, finish."""

    iterable: str
    item_type: Any
    start: Env
    step: Callable[[Env, Value], Env]
    finish: Callable[[Env], Value]


COMPARE: dict[type[ast.cmpop], Callable[[Term, Term], Term]] = {
    ast.Lt: lambda a, b: a < b,
    ast.LtE: lambda a, b: a <= b,
    ast.Gt: lambda a, b: a > b,
    ast.GtE: lambda a, b: a >= b,
}


# --- Texts ---------------------------------------------------------------------------------

# The subset can only compare texts for equality. So each text becomes a unique number, in a
# sort that is separate from int. Solvers decide this much faster than real strings.
TEXT_BITS = 32
_texts: list[str] = []


def text_term(text: str) -> Term:
    if text not in _texts:
        _texts.append(text)
    return z3.BitVecVal(_texts.index(text), TEXT_BITS, state())


@contextmanager
def own_texts() -> Iterator[None]:
    """In this block, the numbers do not depend on the texts of other functions."""
    before = _texts[:]
    _texts.clear()
    try:
        yield
    finally:
        _texts[:] = before


def all_texts() -> tuple[str, ...]:
    """Return the texts in the order of their numbers."""
    return tuple(_texts)


def text_of(term: Term, texts: Sequence[str] = _texts) -> str | None:
    """Return the text that a constant stands for. An unknown number has no text."""
    number = term.as_long()
    return texts[number] if number < len(texts) else None


def constant_term(value: Constant) -> Term | Maybe:
    if value is None:
        return Maybe(z3.BoolVal(True, state()), None)
    if isinstance(value, Member):
        return enum_terms(value.enum)[value.name]
    if isinstance(value, str):
        return text_term(value)
    is_truth = isinstance(value, bool)
    return z3.BoolVal(value, state()) if is_truth else z3.IntVal(value, state())


# --- Enums ---------------------------------------------------------------------------------

# Each enum is a sort of its own, and it contains only its members. So the solvers know that there
# is no other value, and a member is never equal to a number, to a text or to another enum.


@fact
def enum_terms(cls: type) -> dict[str, Term]:
    """Return a term for each member."""
    names = list(dict.fromkeys(members_of(cls).values()))
    enum = f"{cls.__module__}.{cls.__name__}"
    _, terms = z3.EnumSort(enum, [f"{enum}.{name}" for name in names], ctx=state())
    return dict(zip(names, terms, strict=True))


def is_member(value: Any) -> bool:
    return not isinstance(value, Record) and value.sort_kind() == z3.Z3_DATATYPE_SORT


def member_name(term: Any) -> str:
    """Return the name of a member for a person, for example `Status.OPEN`."""
    return ".".join(str(term.decl().name()).split(".")[-2:])


# --- Types ---------------------------------------------------------------------------------

NONE = " is None"  # the end of the name of a condition


def fresh(tp: Any, name: str) -> Value:
    """Create a symbolic value that stands for every value of a type."""
    if (other := other_than_none(tp)) is not None:
        return Maybe(z3.Const(none_symbol_of(name), z3.BoolSort(state())), fresh(other, name))
    if is_record(tp):
        return Record(tp, {k: fresh(h, f"{name}.{k}") for k, h in field_types(tp).items()})
    count_steps()
    return z3.Const(symbol_of(name), sort_of(tp))


def symbol_of(name: str) -> str:
    """Return the name of a constant for the solvers.

    The space makes it different from the words of the solvers, such as `store`.
    """
    return f"{name} "


def none_symbol_of(name: str) -> str:
    """Return the name of the condition that this value is None."""
    return symbol_of(name + NONE)


def shown_name(term: Any) -> str:
    """Return the name of a constant or of its declaration without this space."""
    return str(term.name() if isinstance(term, z3.FuncDeclRef) else term.decl().name()).rstrip()


def sort_of(tp: Any) -> Any:
    if typing.get_origin(tp) is typing.Annotated:
        return sort_of(typing.get_args(tp)[0])
    if tp is int:
        return z3.IntSort(state())
    if tp is bool:
        return z3.BoolSort(state())
    if typing.get_origin(tp) is typing.Literal:
        return z3.BitVecSort(TEXT_BITS, state())
    if is_enum(tp):
        return next(iter(enum_terms(tp).values())).sort()
    raise Untranslatable(f"type {tp} is not supported")


def rules_of(tp: Any, value: Value) -> list[Rule]:
    """Return what a type promises about a value. The names say which part of the type it is.

    The value has the form of this type, as `Translator.fitted` returns it.
    """
    if isinstance(value, Maybe):
        if (other := other_than_none(tp)) is None:
            raise Untranslatable(f"a value does not match its type {tp}")
        rules = [] if value.value is None else rules_of(other, value.value)
        return [replace(r, claim=z3.Or(value.is_none, r.claim)) for r in rules]
    if is_record(tp):
        if not isinstance(value, Record) or value.cls is not tp:
            raise Untranslatable(f"expected a {tp.__name__}")
        rules = [
            replace(rule, name=f"{key}.{rule.name}" if rule.name else key)
            for key, hint in field_types(tp).items()
            for rule in rules_of(hint, value.fields[key])
        ]
        module, asserts = class_asserts(tp)
        for node in asserts:
            rules += assert_rules(node, value, module)
        return rules
    if isinstance(value, Record) or value.sort() != sort_of(tp):
        raise Untranslatable(f"a value does not match its type {tp}")
    if typing.get_origin(tp) is typing.Literal:
        options = [value == text_term(a) for a in typing.get_args(tp)]
        return [Rule("", z3.Or(*options), Origin.TYPE)]
    if typing.get_origin(tp) is not typing.Annotated:
        return []
    base, *limits = typing.get_args(tp)
    if not z3.is_int(value):
        raise Untranslatable(f"only an int can have limits, not {tp}")
    return rules_of(base, value) + [Rule("", limit_rule(x, value), Origin.TYPE) for x in limits]


def assert_rules(node: ast.expr, value: Record, module: Module) -> list[Rule]:
    """Return the rule of one `assert`, after the goals of the calls inside it."""
    inner = Translator()
    claim = inner.truth(node, {"self": value}, module)
    calls = [
        Rule(g.name, g.formula, Origin.ASSERT if g.origin is Origin.ASSERT else Origin.INNER)
        for g in inner.goals
    ]
    return [*calls, Rule(ast.unparse(node), claim, Origin.ASSERT)]


def limit_rule(limit: Any, value: Term) -> Term:
    match limit:
        case Ge(ge=int() as bound):
            return value >= bound
        case Gt(gt=int() as bound):
            return value > bound
        case Le(le=int() as bound):
            return value <= bound
        case Lt(lt=int() as bound):
            return value < bound
    raise Untranslatable(f"type limit {limit!r} is not supported")


# --- Symbolic execution --------------------------------------------------------------------


def is_plain(value: Value) -> bool:
    """Return True for a number, a bool, a text or a member of an enum."""
    return not isinstance(value, Record | Maybe)


def as_maybe(value: Value) -> Maybe:
    return value if isinstance(value, Maybe) else Maybe(z3.BoolVal(False, state()), value)


def decided(condition: Term) -> bool | None:
    """Return the value of a condition that depends on no input, for example `None is None`."""
    if z3.is_true(condition):
        return True
    if z3.is_false(condition):
        return False
    if z3.is_not(condition):
        opposite = decided(condition.children()[0])
        return None if opposite is None else not opposite
    return None


def equal(a: Value, b: Value) -> Term | None:
    """Return the meaning of `a == b`, or None if it is not supported for these types."""
    if isinstance(a, Maybe) or isinstance(b, Maybe):
        a, b = as_maybe(a), as_maybe(b)
        if a.value is None or b.value is None:  # this side is always None
            return b.is_none if a.value is None else a.is_none
        if (same := equal(a.value, b.value)) is None:
            return None
        both, neither = z3.And(a.is_none, b.is_none), (z3.Not(a.is_none), z3.Not(b.is_none))
        return z3.Or(both, z3.And(*neither, same))
    if isinstance(a, Record) or isinstance(b, Record) or a.sort() != b.sort():
        return None
    return a == b


def choose(condition: Term, a: Value, b: Value) -> Value:
    """Return the symbolic value of `a if condition else b`."""
    if isinstance(a, Maybe) or isinstance(b, Maybe):
        a, b = as_maybe(a), as_maybe(b)
        is_same = a.is_none.eq(b.is_none)
        is_none = a.is_none if is_same else z3.If(condition, a.is_none, b.is_none)
        if a.value is None or b.value is None:  # this side has a value only if it is not None
            return Maybe(is_none, b.value if a.value is None else a.value)
        return Maybe(is_none, choose(condition, a.value, b.value))
    if isinstance(a, Record) and isinstance(b, Record) and a.cls is b.cls:
        return Record(a.cls, {k: choose(condition, a.fields[k], b.fields[k]) for k in a.fields})
    if isinstance(a, Record) or isinstance(b, Record) or a.sort() != b.sort():
        raise Untranslatable("two branches give values of different types")
    return a if a.eq(b) else z3.If(condition, a, b)


def shape(value: Value) -> Any:
    """Return the type of a value. The proof of a loop keeps the rules of the first type."""
    if isinstance(value, Record):
        return value.cls, {key: shape(part) for key, part in value.fields.items()}
    if isinstance(value, Maybe):
        return None, None if value.value is None else shape(value.value)
    return str(value.sort())


def facts_in(premise: Term) -> Iterator[Term]:
    """Return the parts of a premise that are true too: each part of an `and`."""
    yield premise
    if z3.is_and(premise):
        for part in premise.children():
            yield from facts_in(part)
    elif z3.is_not(premise):
        [opposite] = premise.children()
        if z3.is_not(opposite):
            yield from facts_in(opposite.children()[0])
        elif z3.is_or(opposite):
            for part in opposite.children():
                yield from facts_in(z3.Not(part))


def merge(paths: list[tuple[tuple[Term, ...], Value]]) -> Value:
    result = paths[-1][1]
    for conditions, value in reversed(paths[:-1]):
        result = choose(all_of(conditions), value, result)
    return result


def all_of(conditions: tuple[Term, ...]) -> Term:
    return conditions[0] if len(conditions) == 1 else z3.And(*conditions)


@dataclass(slots=True)
class Translator:
    """Runs functions on symbolic values and collects the goals that they create."""

    goals: list[Goal] = field(default_factory=list)
    premises: list[Term] = field(default_factory=list)
    claimed: list[Term] = field(default_factory=list)  # goals that later goals may assume
    active: list[Any] = field(default_factory=list)
    is_inside_loop: bool = False  # for the goals that come next

    @contextmanager
    def assuming(self, *conditions: Term) -> Iterator[None]:
        size, claims = len(self.premises), len(self.claimed)
        self.premises.extend(conditions)
        try:
            yield
        finally:
            del self.premises[size:]
            del self.claimed[claims:]

    def check_possible(self, what: str) -> None:
        """Reject contradictory assumptions: they would make every claim true."""
        solver = z3.Solver(ctx=state())
        solver.set("timeout", 10_000)
        solver.add(*self.premises)
        match solver.check():
            case z3.unsat:
                raise Untranslatable(f"no value satisfies the types of {what}")
            case z3.unknown:
                raise Untranslatable(f"z3 cannot find a value for the types of {what}")

    @contextmanager
    def given(self, what: str, *values: tuple[str, Any, Value]) -> Iterator[None]:
        """Assume the types of values that already exist, but only what they really promise."""
        rules = [(name, rule) for name, tp, value in values for rule in rules_of(tp, value)]
        with self.assuming(*[rule.claim for _, rule in rules if rule.assumable]):
            self.check_possible(what)
            for name, _, value in values:
                if isinstance(value, Maybe):  # None must not hide a type without values
                    with self.assuming(z3.Not(value.is_none)):
                        self.check_possible(f"{name}, except None")
            for name, rule in rules:
                if not rule.assumable:
                    self.require(f"{name}: {rule.name}", "", rule.claim)
            yield

    def require(
        self,
        name: str,
        where: str,
        claim: Term,
        origin: Origin = Origin.INNER,
        *,
        is_result: bool = False,
        path: tuple[str, ...] = (),
    ) -> None:
        """Add a goal. Later goals in the same scope may assume it.

        This is sound because a case passes only if every goal is proved. A goal about the results
        is always necessary, because a case without a goal proves nothing.
        """
        known = (*self.premises, *self.claimed)
        count_steps(len(known))
        if not is_result and any(claim.eq(other) for other in known):
            return
        goal = Goal(name, where, known, claim, origin, self.is_inside_loop, is_result, path)
        self.goals.append(goal)
        self.claimed.append(claim)

    def require_type(self, name: str, where: str, tp: Any, value: Value) -> Value:
        """Require everything that a type promises, and return the value in the form of the type."""
        value = self.fitted(name, where, tp, value)
        for rule in rules_of(tp, value):
            title = f"{name}: {rule.name}" if rule.name else name
            self.require(title, where, rule.claim, rule.origin)
        return value

    def fitted(self, name: str, where: str, tp: Any, value: Value) -> Value:
        """Return the same value in the form of a type: a `Maybe` only for `X | None`."""
        return as_maybe(value) if other_than_none(tp) else self.existing(name, where, value)

    def existing(self, name: str, where: str, value: Value) -> Value:
        """Require that a value is not None, because Python stops with an error for None."""
        value = self.narrowed(value)
        if not isinstance(value, Maybe):
            return value
        if value.value is None:
            raise Untranslatable(f"{where}: {name}: this value is always None")
        self.require(f"{name} is not None", where, z3.Not(value.is_none))
        return value.value

    def narrowed(self, value: Value) -> Value:
        """Return X for a value of the type `X | None`, if this path has compared it with None."""
        if isinstance(value, Maybe) and value.value is not None:
            fact = z3.Not(value.is_none)
            if z3.is_false(value.is_none) or any(
                fact.eq(part) for premise in self.premises for part in facts_in(premise)
            ):
                return value.value
        return value

    # Expressions

    def expr(self, node: ast.expr, env: Env, module: Module) -> Value:
        count_steps()
        try:
            return self.narrowed(self._expr(node, env, module))
        except z3.Z3Exception as error:
            raise reject(node, module, "types do not match") from error

    def used(self, node: ast.expr, env: Env, module: Module) -> Term | Record:
        """Return a value that Python uses at this place. So it cannot be None."""
        name = f"`{ast.unparse(node).splitlines()[0]}`"
        return self.existing(name, location(node, module), self.expr(node, env, module))

    def number(self, node: ast.expr, env: Env, module: Module) -> Term:
        value = self.used(node, env, module)
        if isinstance(value, Record) or not z3.is_int(value):
            raise reject(node, module, "expected an int")
        return value

    def truth(self, node: ast.expr, env: Env, module: Module) -> Term:
        value = self.expr(node, env, module)
        if isinstance(value, Maybe):  # None is false, but `a and b` returns it, and not a bool
            raise reject(node, module, "this value can be None, so compare it with None first")
        if isinstance(value, Record) or not z3.is_bool(value):
            raise reject(node, module, "expected a bool")
        return value

    def _expr(self, node: ast.expr, env: Env, module: Module) -> Value:
        match node:
            case ast.Constant(value=int() | str() | None as constant):
                return constant_term(constant)
            case ast.Name(id=name) if name in env:
                if env[name] is MISSING:
                    raise reject(node, module, "this name has no value on one path")
                return env[name]
            case ast.Name() | ast.Attribute() if is_global(node, module):
                return constant_term(read_constant(node, module))
            case ast.Attribute(value=owner, attr=name):
                record = self.used(owner, env, module)
                if isinstance(record, Record) and name in record.fields:
                    return record.fields[name]
                if is_member(record):
                    raise reject(node, module, "compare the member, and not its name or its value")
            case ast.UnaryOp(op=ast.Not(), operand=operand):
                return z3.Not(self.truth(operand, env, module))
            case ast.UnaryOp(op=ast.USub(), operand=operand):
                return -self.number(operand, env, module)
            case ast.BoolOp(op=op, values=values):
                return self._bool_op(op, values, env, module)
            case ast.IfExp(test=test, body=body, orelse=orelse):
                condition = self.truth(test, env, module)
                if (answer := decided(condition)) is not None:  # the other part never runs
                    return self.expr(body if answer else orelse, env, module)
                with self.assuming(condition):
                    a = self.expr(body, env, module)
                with self.assuming(z3.Not(condition)):
                    b = self.expr(orelse, env, module)
                return choose(condition, a, b)
            case ast.Compare(left=left, ops=ops, comparators=rest):
                terms: list[Term] = []
                for a, comparison, b in zip([left, *rest], ops, rest, strict=False):
                    with self.assuming(*terms):  # `a < b < c` runs `c` only if `a < b` is true
                        terms.append(self._compare(a, comparison, b, env, module))
                return terms[0] if len(terms) == 1 else z3.And(*terms)
            case ast.BinOp():
                return self._arithmetic(node, env, module)
            case ast.Call(func=ast.Name(id=name)) if name not in env:
                return self._call(node, name, env, module)
        raise reject(node, module, "not in the supported subset")

    def _bool_op(self, op: ast.boolop, values: list[ast.expr], env: Env, module: Module) -> Term:
        is_and = isinstance(op, ast.And)
        terms: list[Term] = []
        for value in values:  # later operands run only if the earlier ones did not decide
            if terms and decided(terms[-1]) is (not is_and):
                break
            with self.assuming(*[t if is_and else z3.Not(t) for t in terms]):
                terms.append(self.truth(value, env, module))
        return z3.And(*terms) if is_and else z3.Or(*terms)

    def _compare(self, a: ast.expr, op: ast.cmpop, b: ast.expr, env: Env, module: Module) -> Term:
        if type(op) in COMPARE:
            return COMPARE[type(op)](self.number(a, env, module), self.number(b, env, module))
        x = self.expr(a, env, module)
        if isinstance(op, ast.Is | ast.IsNot) and is_none(b):
            found = as_maybe(x).is_none
            return found if isinstance(op, ast.Is) else z3.Not(found)
        y = self.expr(b, env, module)
        found = equal(x, y)
        parts = [as_maybe(value).value for value in (x, y)]
        are_members = [part is None or is_member(part) for part in parts]
        if found is None:
            reason = "compare a member of an enum only with a member of the same enum"
            raise reject(
                a, module, reason if any(are_members) else "these values cannot be compared"
            )
        # Each member of an enum exists one time. So for two members, `is` means the same as `==`.
        if isinstance(op, ast.Eq) or (isinstance(op, ast.Is) and all(are_members)):
            return found
        if isinstance(op, ast.NotEq) or (isinstance(op, ast.IsNot) and all(are_members)):
            return x != y if is_plain(x) and is_plain(y) else z3.Not(found)
        raise reject(a, module, "this comparison is not supported")

    def _arithmetic(self, node: ast.BinOp, env: Env, module: Module) -> Term:
        a, b = self.number(node.left, env, module), self.number(node.right, env, module)
        match node.op:
            case ast.Add():
                return a + b
            case ast.Sub():
                return a - b
            case ast.Mult():
                return a * b
            case ast.FloorDiv() | ast.Mod():
                # z3 division is Euclidean. It equals Python's only for a positive divisor.
                if z3.is_int_value(b) and b.as_long() > 0:
                    return a / b if isinstance(node.op, ast.FloorDiv) else a % b
                raise reject(node, module, "the divisor must be a positive constant")
        raise reject(node, module, "this operator is not supported")

    def _call(self, node: ast.Call, name: str, env: Env, module: Module) -> Value:
        found = find(node.func, module)
        if found is min or found is max:
            if len(node.args) != 2 or node.keywords:
                raise reject(node, module, f"{name} needs exactly two arguments")
            a, b = (self.number(arg, env, module) for arg in node.args)
            return z3.If(a <= b, a, b) if found is min else z3.If(a >= b, a, b)

        target = object_of(found)
        args = [self.expr(arg, env, module) for arg in node.args]
        keywords = {k.arg: self.expr(k.value, env, module) for k in node.keywords if k.arg}
        if len(keywords) != len(node.keywords):
            raise reject(node, module, "** is not supported")
        try:
            bound = signature(target).bind(*args, **keywords).arguments
        except TypeError as error:
            raise reject(node, module, str(error)) from error
        where = location(node, module)
        if is_record(target):
            fields = {
                key: self.fitted(f"{name}.{key}", where, tp, bound[key])
                for key, tp in field_types(target).items()
            }
            return self.require_type(f"{name} is valid", where, target, Record(target, fields))
        return self.checked_call(target, dict(bound), where, name)

    # Statements

    def block(self, body: list[ast.stmt], env: Env, module: Module) -> list[Outcome]:
        """Run statements and return the paths. Together, their conditions contain each case."""
        if not body:
            return [Outcome("next", env, None)]
        node, rest = body[0], body[1:]
        match node:
            case ast.Pass() | ast.Expr(value=ast.Constant(value=str())):
                return self.block(rest, env, module)
            case ast.Assign(targets=[ast.Name(id=name)], value=value):
                return self.block(rest, {**env, name: self.expr(value, env, module)}, module)
            case ast.AugAssign(target=ast.Name(id=name) as target, op=op, value=value):
                current = ast.copy_location(ast.Name(name, ast.Load()), target)
                total = ast.copy_location(ast.BinOp(current, op, value), node)
                return self.block(rest, {**env, name: self.expr(total, env, module)}, module)
            case ast.If(test=test, body=then, orelse=orelse):
                branches = self._branches(
                    self.truth(test, env, module), (then, orelse), env, module
                )
                return self._after(*branches, rest, module)
            case ast.Continue():
                return [Outcome("continue", env, None)]
            case ast.Return(value=ast.expr() as value):
                return [Outcome("return", env, self.expr(value, env, module))]
        raise reject(node, module, "this statement is not supported here")

    def _branches(
        self, condition: Term, bodies: tuple[list[ast.stmt], ...], env: Env, module: Module
    ) -> tuple[list[Outcome], list[Term]]:
        """Run the two branches of an `if`. Return their paths, and what their goals say."""
        ends, claims = list[Outcome](), list[Term]()
        for choice, body in zip((condition, z3.Not(condition)), bodies, strict=True):
            if decided(choice) is False:
                continue  # no input leads here. For example, a name is always None on this path
            with self.assuming(choice):
                before = len(self.claimed)
                for end in self.block(body, env, module):
                    ends.append(replace(end, conditions=(choice, *end.conditions)))
                claims += [z3.Implies(choice, claim) for claim in self.claimed[before:]]
        return ends, claims

    def _after(
        self, ends: list[Outcome], claims: list[Term], rest: list[ast.stmt], module: Module
    ) -> list[Outcome]:
        """Run the statements after an `if`, and return all complete paths."""
        complete = [end for end in ends if end.kind != "next"]
        others = [end for end in ends if end.kind == "next"]
        for path in self._joined(others, is_everything=not complete):
            with self.assuming(*path.conditions):
                self.claimed += claims
                tails = self.block(rest, path.env, module)
            complete += [
                replace(tail, conditions=(*path.conditions, *tail.conditions)) for tail in tails
            ]
        return complete

    def _joined(self, paths: list[Outcome], *, is_everything: bool) -> list[Outcome]:
        """Make one path from all paths that continue, so the rest of the function runs one time.

        Without this, each `if` makes the work two times longer. Names with different types need
        separate paths.
        """
        if len(paths) < 2:
            return paths
        env: Env = dict.fromkeys((name for path in paths for name in path.env), MISSING)
        try:
            for name in env:
                values = [path.env.get(name, MISSING) for path in paths]
                if all(value is values[0] for value in values):
                    env[name] = values[0]
                elif not any(value is MISSING for value in values):
                    env[name] = merge([(p.conditions, self._value_after(p, name)) for p in paths])
        except Untranslatable:
            return paths
        # If these are all paths, then the condition of one of them is always true.
        reached = () if is_everything else (z3.Or(*[all_of(path.conditions) for path in paths]),)
        return [Outcome("next", env, None, reached)]

    def _value_after(self, path: Outcome, name: str) -> Value:
        """Return the value at the end of a path, which perhaps has compared it with None."""
        with self.assuming(*path.conditions):
            return self.narrowed(path.env[name])

    def returned(self, function: Any, body: list[ast.stmt], env: Env) -> Value:
        outcomes = self.block(body, env, Module(function.__module__).inside(function))
        if any(o.kind != "return" for o in outcomes):
            raise Untranslatable(f"{function.__name__}: a path ends without a return value")
        return merge([(o.conditions, typing.cast(Value, o.value)) for o in outcomes])

    def checked_call(self, function: Any, env: Env, where: str, name: str) -> Value:
        """Require the declared type of each argument, and run the function."""
        types = function_types(function)
        arguments = {
            parameter: self.require_type(
                f"{name}({parameter}) type", where, types[parameter], value
            )
            for parameter, value in env.items()
        }
        return self.call(function, arguments)

    def call(self, function: Any, env: Env) -> Value:
        """Run a function without loops, and require its declared return type.

        The caller must know that the arguments have their declared types.
        """
        node, module = function_node(function), Module(function.__module__)
        if function in self.active:
            raise Untranslatable(f"{function.__name__} is recursive")
        self.active.append(function)
        try:
            result = self.returned(function, node.body, env)
        finally:
            self.active.pop()
        returns, where = function_types(function)["return"], location(node, module)
        return self.require_type(f"{function.__name__} return type", where, returns, result)

    def split_loop(self, function: Any, env: Env) -> Loop | None:
        """Split a function at its only top-level loop. Return None if it has no loop."""
        node, module = function_node(function), Module(function.__module__).inside(function)
        types = function_types(function)
        index = next((i for i, s in enumerate(node.body) if isinstance(s, ast.For)), None)
        if index is None:
            return None
        loop, after = node.body[index], node.body[index + 1 :]
        match loop:
            case ast.For(target=ast.Name(id=item), iter=ast.Name(id=iterable), orelse=[]):
                element = item_type(types.get(iterable))
            case _:
                element = None
        if element is None:
            raise reject(loop, module, "the loop must go over a tuple parameter")
        assert isinstance(loop, ast.For)

        before = self.block(node.body[:index], env, module)
        if len(before) != 1 or before[0].kind != "next":
            reason = "before the loop, a name has two types, or a path stops"
            raise reject(loop, module, reason)
        setup = before[0].env
        if item in setup or iterable in setup:
            raise reject(loop, module, "a loop name is also used for another value")
        written = {
            n.id
            for statement in loop.body
            for n in ast.walk(statement)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        }
        if item in written:
            raise reject(loop, module, "the loop body changes the loop variable")
        carried = [name for name in setup if name in written and setup[name] is not MISSING]

        def step(state: Env, value: Value) -> Env:
            ends = self.block(loop.body, {**setup, **state, item: value}, module)
            if any(end.kind == "return" for end in ends):
                raise reject(loop, module, "return inside a loop is not supported")
            after_item = {n: merge([(end.conditions, end.env[n]) for end in ends]) for n in carried}
            for name, total in after_item.items():
                if shape(total) != shape(setup[name]):
                    raise reject(loop, module, f"the loop changes the type of {name}")
            return after_item

        def finish(state: Env) -> Value:
            # Names first assigned inside the loop stay unknown: the tuple can be empty.
            result = self.returned(function, after, {**setup, **state})
            where = location(node, module)
            name = f"{function.__name__} return type"
            return self.require_type(name, where, types["return"], result)

        return Loop(iterable, element, {n: setup[n] for n in carried}, step, finish)
