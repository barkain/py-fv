"""Translate a small, typed subset of Python into z3 terms.

The translation reads source code and never runs the function. Everything outside the
subset raises `Untranslatable`, so unsupported code can never pass by accident.
"""

import ast
import dataclasses
import inspect
import typing
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from types import FunctionType
from typing import Any

import z3
from annotated_types import Ge, Gt, Le, Lt

from pyfv.source import Untranslatable, class_asserts, function_node, location, reject

type Term = Any  # a z3 expression; z3 has no type stubs
type Value = Term | Record
type Env = dict[str, Value]


@dataclass(frozen=True, slots=True)
class Record:
    """A symbolic instance of a frozen dataclass."""

    cls: type
    fields: dict[str, Value]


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


@dataclass(frozen=True, slots=True)
class Loop:
    """A function of the form: setup, one `for` over a tuple parameter, finish."""

    iterable: str
    item_type: Any
    start: Env
    step: Callable[[Env, Value], Env]
    finish: Callable[[Env], Value]


@dataclass(frozen=True, slots=True)
class Scope:
    """The global names and the source object that an expression belongs to."""

    names: dict[str, Any]
    owner: Any


COMPARE: dict[type[ast.cmpop], Callable[[Term, Term], Term]] = {
    ast.Lt: lambda a, b: a < b,
    ast.LtE: lambda a, b: a <= b,
    ast.Gt: lambda a, b: a > b,
    ast.GtE: lambda a, b: a >= b,
}


# --- Texts ---------------------------------------------------------------------------------

# The subset can only compare texts for equality. So each text becomes a unique number, in a
# sort that is separate from int. Solvers decide this much faster than real strings.
TEXT = z3.BitVecSort(32)
_texts: list[str] = []


def text_term(text: str) -> Term:
    if text not in _texts:
        _texts.append(text)
    return z3.BitVecVal(_texts.index(text), TEXT)


def text_of(term: Term) -> str | None:
    """Return the text that a constant stands for. An unknown number has no text."""
    number = term.as_long()
    return _texts[number] if number < len(_texts) else None


# --- Types ---------------------------------------------------------------------------------


def resolve(tp: Any) -> Any:
    while isinstance(tp, typing.TypeAliasType):
        tp = tp.__value__
    return tp


def hints(obj: Any) -> dict[str, Any]:
    return typing.get_type_hints(obj, include_extras=True)


def item_type(tp: Any) -> Any | None:
    """Return X for `tuple[X, ...]`, else None."""
    args = typing.get_args(resolve(tp))
    is_sequence = typing.get_origin(resolve(tp)) is tuple and len(args) == 2 and args[1] is ...
    return args[0] if is_sequence else None


def fresh(tp: Any, name: str) -> Value:
    """Create a symbolic value that stands for every value of a type."""
    tp = resolve(tp)
    if isinstance(tp, type) and dataclasses.is_dataclass(tp):
        class_asserts(tp)
        return Record(tp, {k: fresh(h, f"{name}.{k}") for k, h in hints(tp).items()})
    return z3.Const(name, sort_of(tp))


def sort_of(tp: Any) -> Any:
    tp = resolve(tp)
    if typing.get_origin(tp) is typing.Annotated:
        return sort_of(typing.get_args(tp)[0])
    if tp is int:
        return z3.IntSort()
    if tp is bool:
        return z3.BoolSort()
    is_literal = typing.get_origin(tp) is typing.Literal
    if is_literal and all(isinstance(a, str) for a in typing.get_args(tp)):
        return TEXT
    raise Untranslatable(f"type {tp} is not supported")


def rules_of(tp: Any, value: Value) -> list[Rule]:
    """Return what a type promises about a value. The names say which part of the type it is."""
    tp = resolve(tp)
    if isinstance(tp, type) and dataclasses.is_dataclass(tp):
        if not isinstance(value, Record) or value.cls is not tp:
            raise Untranslatable(f"expected a {tp.__name__}")
        asserts = class_asserts(tp)  # first, because it checks the fields too
        rules = [
            dataclasses.replace(rule, name=f"{key}.{rule.name}" if rule.name else key)
            for key, hint in hints(tp).items()
            for rule in rules_of(hint, value.fields[key])
        ]
        if asserts:
            scope = Scope(vars(tp)["__post_init__"].__globals__, tp)
            for node in asserts:
                rules += assert_rules(node, value, scope)
        return rules
    if isinstance(value, Record) or value.sort() != sort_of(tp):
        raise Untranslatable(f"a value does not match its type {tp}")
    if typing.get_origin(tp) is typing.Literal:
        options = [value == text_term(a) for a in typing.get_args(tp)]
        return [Rule("", z3.Or(*options), Origin.TYPE)]
    if typing.get_origin(tp) is not typing.Annotated:
        return []
    base, *limits = typing.get_args(tp)
    if value.sort() != z3.IntSort():
        raise Untranslatable(f"only an int can have limits, not {tp}")
    return rules_of(base, value) + [Rule("", limit_rule(x, value), Origin.TYPE) for x in limits]


def assert_rules(node: ast.expr, value: Record, scope: Scope) -> list[Rule]:
    """Return the rule of one `assert`, after the goals of the calls inside it."""
    inner = Translator()
    claim = inner.truth(node, {"self": value}, scope)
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


def check_annotations(function: Any) -> dict[str, Any]:
    names = [*inspect.signature(function).parameters, "return"]
    types = hints(function)
    if missing := [n for n in names if n not in types]:
        raise Untranslatable(f"{function.__name__}: no type for {', '.join(missing)}")
    return types


# --- Symbolic execution --------------------------------------------------------------------


def choose(condition: Term, a: Value, b: Value) -> Value:
    """Return the symbolic value of `a if condition else b`."""
    if isinstance(a, Record) and isinstance(b, Record) and a.cls is b.cls:
        return Record(a.cls, {k: choose(condition, a.fields[k], b.fields[k]) for k in a.fields})
    if isinstance(a, Record) or isinstance(b, Record) or a.sort() != b.sort():
        raise Untranslatable("two branches give values of different types")
    return z3.If(condition, a, b)


def shape(value: Value) -> Any:
    """Return the type of a value. The proof of a loop keeps the rules of the first type."""
    if isinstance(value, Record):
        return value.cls, {key: shape(part) for key, part in value.fields.items()}
    return str(value.sort())


def merge(paths: list[tuple[tuple[Term, ...], Value]]) -> Value:
    result = paths[-1][1]
    for conditions, value in reversed(paths[:-1]):
        result = choose(z3.And(*conditions), value, result)
    return result


@dataclass(slots=True)
class Translator:
    """Runs functions on symbolic values and collects the goals that they create."""

    goals: list[Goal] = field(default_factory=list)
    premises: list[Term] = field(default_factory=list)
    claimed: list[Term] = field(default_factory=list)  # goals that later goals may assume
    active: list[Any] = field(default_factory=list)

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
        solver = z3.Solver()
        solver.add(*self.premises)
        if solver.check() == z3.unsat:
            raise Untranslatable(f"no value satisfies the types of {what}")

    @contextmanager
    def given(self, what: str, *values: tuple[str, Any, Value]) -> Iterator[None]:
        """Assume the types of values that already exist, but only what they really promise."""
        rules = [(name, rule) for name, tp, value in values for rule in rules_of(tp, value)]
        with self.assuming(*[rule.claim for _, rule in rules if rule.assumable]):
            self.check_possible(what)
            for name, rule in rules:
                if not rule.assumable:
                    self.require(f"{name}: {rule.name}", "", rule.claim)
            yield

    def require(self, name: str, where: str, claim: Term, origin: Origin = Origin.INNER) -> None:
        """Add a goal. Later goals in the same scope may assume it.

        This is sound because a case passes only if every goal is proved.
        """
        known = (*self.premises, *self.claimed)
        if any(claim.eq(other) for other in known):
            return
        self.goals.append(Goal(name, where, known, claim, origin))
        self.claimed.append(claim)

    def require_type(self, name: str, where: str, tp: Any, value: Value) -> None:
        for rule in rules_of(tp, value):
            title = f"{name}: {rule.name}" if rule.name else name
            self.require(title, where, rule.claim, rule.origin)

    # Expressions

    def expr(self, node: ast.expr, env: Env, scope: Scope) -> Value:
        try:
            return self._expr(node, env, scope)
        except z3.Z3Exception as error:
            raise reject(node, scope.owner, "types do not match") from error

    def number(self, node: ast.expr, env: Env, scope: Scope) -> Term:
        value = self.expr(node, env, scope)
        if isinstance(value, Record) or value.sort() != z3.IntSort():
            raise reject(node, scope.owner, "expected an int")
        return value

    def truth(self, node: ast.expr, env: Env, scope: Scope) -> Term:
        value = self.expr(node, env, scope)
        if isinstance(value, Record) or value.sort() != z3.BoolSort():
            raise reject(node, scope.owner, "expected a bool")
        return value

    def _expr(self, node: ast.expr, env: Env, scope: Scope) -> Value:
        match node:
            case ast.Constant(value=bool() as constant):
                return z3.BoolVal(constant)
            case ast.Constant(value=int() as constant):
                return z3.IntVal(constant)
            case ast.Constant(value=str() as constant):
                return text_term(constant)
            case ast.Name(id=name) if name in env:
                return env[name]
            case ast.Attribute(value=owner, attr=name):
                record = self.expr(owner, env, scope)
                if isinstance(record, Record) and name in record.fields:
                    return record.fields[name]
            case ast.UnaryOp(op=ast.Not(), operand=operand):
                return z3.Not(self.truth(operand, env, scope))
            case ast.UnaryOp(op=ast.USub(), operand=operand):
                return -self.number(operand, env, scope)
            case ast.BoolOp(op=op, values=values):
                return self._bool_op(op, values, env, scope)
            case ast.IfExp(test=test, body=body, orelse=orelse):
                condition = self.truth(test, env, scope)
                with self.assuming(condition):
                    a = self.expr(body, env, scope)
                with self.assuming(z3.Not(condition)):
                    b = self.expr(orelse, env, scope)
                return choose(condition, a, b)
            case ast.Compare(left=left, ops=ops, comparators=rest):
                terms: list[Term] = []
                for a, comparison, b in zip([left, *rest], ops, rest, strict=False):
                    with self.assuming(*terms):  # `a < b < c` runs `c` only if `a < b` is true
                        terms.append(self._compare(a, comparison, b, env, scope))
                return z3.And(*terms)
            case ast.BinOp(left=left, op=op, right=right):
                return self._arithmetic(node, left, op, right, env, scope)
            case ast.Call(func=ast.Name(id=name)) if name not in env:
                return self._call(node, name, env, scope)
        raise reject(node, scope.owner, "not in the supported subset")

    def _bool_op(self, op: ast.boolop, values: list[ast.expr], env: Env, scope: Scope) -> Term:
        is_and = isinstance(op, ast.And)
        terms: list[Term] = []
        for value in values:  # later operands run only if the earlier ones did not decide
            with self.assuming(*[t if is_and else z3.Not(t) for t in terms]):
                terms.append(self.truth(value, env, scope))
        return z3.And(*terms) if is_and else z3.Or(*terms)

    def _compare(self, a: ast.expr, op: ast.cmpop, b: ast.expr, env: Env, scope: Scope) -> Term:
        if type(op) in COMPARE:
            return COMPARE[type(op)](self.number(a, env, scope), self.number(b, env, scope))
        x, y = self.expr(a, env, scope), self.expr(b, env, scope)
        if isinstance(x, Record) or isinstance(y, Record) or x.sort() != y.sort():
            raise reject(a, scope.owner, "these values cannot be compared")
        if isinstance(op, ast.Eq | ast.NotEq):
            return x == y if isinstance(op, ast.Eq) else x != y
        raise reject(a, scope.owner, "this comparison is not supported")

    def _arithmetic(
        self, node: ast.expr, left: ast.expr, op: ast.operator, right: ast.expr, env: Env, s: Scope
    ) -> Term:
        a, b = self.number(left, env, s), self.number(right, env, s)
        match op:
            case ast.Add():
                return a + b
            case ast.Sub():
                return a - b
            case ast.Mult():
                return a * b
            case ast.FloorDiv() | ast.Mod():
                # z3 division is Euclidean. It equals Python's only for a positive divisor.
                if z3.is_int_value(b) and b.as_long() > 0:
                    return a / b if isinstance(op, ast.FloorDiv) else a % b
                raise reject(node, s.owner, "the divisor must be a positive constant")
        raise reject(node, s.owner, "this operator is not supported")

    def _call(self, node: ast.Call, name: str, env: Env, scope: Scope) -> Value:
        if name in ("min", "max") and name not in scope.names:
            if len(node.args) != 2 or node.keywords:
                raise reject(node, scope.owner, f"{name} needs exactly two arguments")
            a, b = (self.number(arg, env, scope) for arg in node.args)
            return z3.If(a <= b, a, b) if name == "min" else z3.If(a >= b, a, b)

        target: Any = scope.names.get(name)
        is_record = isinstance(target, type) and dataclasses.is_dataclass(target)
        if not is_record and not isinstance(target, FunctionType):
            raise reject(node, scope.owner, "this call is not supported")
        args = [self.expr(arg, env, scope) for arg in node.args]
        keywords = {k.arg: self.expr(k.value, env, scope) for k in node.keywords if k.arg}
        if len(keywords) != len(node.keywords):
            raise reject(node, scope.owner, "** is not supported")
        try:
            bound = inspect.signature(target).bind(*args, **keywords).arguments
        except TypeError as error:
            raise reject(node, scope.owner, str(error)) from error
        where = location(node, scope.owner)
        if is_record:
            record = Record(target, dict(bound))
            self.require_type(f"{name} is valid", where, target, record)
            return record
        types = check_annotations(target)
        for parameter, value in bound.items():
            self.require_type(f"{name}({parameter}) type", where, types[parameter], value)
        return self.call(target, dict(bound))

    # Statements

    def block(self, body: list[ast.stmt], env: Env, scope: Scope) -> list[Outcome]:
        """Run statements and return one outcome for each path."""
        if not body:
            return [Outcome("next", env, None)]
        node, rest = body[0], body[1:]
        match node:
            case ast.Pass() | ast.Expr(value=ast.Constant(value=str())):
                return self.block(rest, env, scope)
            case ast.Assign(targets=[ast.Name(id=name)], value=value):
                return self.block(rest, {**env, name: self.expr(value, env, scope)}, scope)
            case ast.AugAssign(target=ast.Name(id=name) as target, op=op, value=value):
                current = ast.copy_location(ast.Name(name, ast.Load()), target)
                total = ast.copy_location(ast.BinOp(current, op, value), node)
                return self.block(rest, {**env, name: self.expr(total, env, scope)}, scope)
            case ast.If(test=test, body=then, orelse=orelse):
                condition = self.truth(test, env, scope)
                return [
                    outcome
                    for choice, branch in ((condition, then), (z3.Not(condition), orelse))
                    for outcome in self._branch(choice, branch, rest, env, scope)
                ]
            case ast.Continue():
                return [Outcome("continue", env, None)]
            case ast.Return(value=ast.expr() as value):
                return [Outcome("return", env, self.expr(value, env, scope))]
        raise reject(node, scope.owner, "this statement is not supported here")

    def _branch(
        self, choice: Term, branch: list[ast.stmt], rest: list[ast.stmt], env: Env, scope: Scope
    ) -> Iterator[Outcome]:
        with self.assuming(choice):
            for end in self.block(branch, env, scope):
                conditions = (choice, *end.conditions)
                if end.kind != "next":
                    yield Outcome(end.kind, end.env, end.value, conditions)
                    continue
                with self.assuming(*end.conditions):
                    tails = self.block(rest, end.env, scope)
                for tail in tails:
                    yield Outcome(tail.kind, tail.env, tail.value, conditions + tail.conditions)

    def returned(self, body: list[ast.stmt], env: Env, scope: Scope) -> Value:
        outcomes = self.block(body, env, scope)
        if any(o.kind != "return" for o in outcomes):
            raise Untranslatable(f"{scope.owner.__name__}: a path ends without a return value")
        return merge([(o.conditions, typing.cast(Value, o.value)) for o in outcomes])

    def call(self, function: Any, env: Env) -> Value:
        """Run a function without loops, and require its declared return type."""
        node = function_node(function)
        if function in self.active:
            raise Untranslatable(f"{function.__name__} is recursive")
        self.active.append(function)
        try:
            result = self.returned(node.body, env, Scope(function.__globals__, function))
        finally:
            self.active.pop()
        returns = check_annotations(function)["return"]
        self.require_type(
            f"{function.__name__} return type", location(node, function), returns, result
        )
        return result

    def split_loop(self, function: Any, env: Env) -> Loop | None:
        """Split a function at its only top-level loop. Return None if it has no loop."""
        node, scope = function_node(function), Scope(function.__globals__, function)
        types = check_annotations(function)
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
            raise reject(loop, function, "the loop must go over a tuple parameter")
        assert isinstance(loop, ast.For)

        before = self.block(node.body[:index], env, scope)
        if len(before) != 1 or before[0].kind != "next":
            raise reject(loop, function, "no branches are supported before the loop")
        setup = before[0].env
        if item in setup or iterable in setup:
            raise reject(loop, function, "a loop name is also used for another value")
        written = {
            n.id
            for statement in loop.body
            for n in ast.walk(statement)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        }
        if item in written:
            raise reject(loop, function, "the loop body changes the loop variable")
        carried = [name for name in setup if name in written]

        def step(state: Env, value: Value) -> Env:
            ends = self.block(loop.body, {**setup, **state, item: value}, scope)
            if any(end.kind == "return" for end in ends):
                raise reject(loop, function, "return inside a loop is not supported")
            after_item = {n: merge([(end.conditions, end.env[n]) for end in ends]) for n in carried}
            for name, total in after_item.items():
                if shape(total) != shape(setup[name]):
                    raise reject(loop, function, f"the loop changes the type of {name}")
            return after_item

        def finish(state: Env) -> Value:
            # Names first assigned inside the loop stay unknown: the tuple can be empty.
            result = self.returned(after, {**setup, **state}, scope)
            where = location(node, function)
            self.require_type(f"{function.__name__} return type", where, types["return"], result)
            return result

        return Loop(iterable, element, {n: setup[n] for n in carried}, step, finish)
