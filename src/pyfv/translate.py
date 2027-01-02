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

from pyfv.annotations import field_types, function_types, is_record, item_type, signature
from pyfv.constants import Constant, is_global, read_constant
from pyfv.isolation import Untranslatable, count_steps, state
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


def constant_term(value: Constant) -> Term:
    if isinstance(value, str):
        return text_term(value)
    is_truth = isinstance(value, bool)
    return z3.BoolVal(value, state()) if is_truth else z3.IntVal(value, state())


# --- Types ---------------------------------------------------------------------------------


def fresh(tp: Any, name: str) -> Value:
    """Create a symbolic value that stands for every value of a type."""
    if is_record(tp):
        return Record(tp, {k: fresh(h, f"{name}.{k}") for k, h in field_types(tp).items()})
    count_steps()
    return z3.Const(symbol_of(name), sort_of(tp))


def symbol_of(name: str) -> str:
    """Return the name of a constant for the solvers.

    The space makes it different from the words of the solvers, such as `store`.
    """
    return f"{name} "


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
    raise Untranslatable(f"type {tp} is not supported")


def rules_of(tp: Any, value: Value) -> list[Rule]:
    """Return what a type promises about a value. The names say which part of the type it is."""
    count_steps()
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


def choose(condition: Term, a: Value, b: Value) -> Value:
    """Return the symbolic value of `a if condition else b`."""
    count_steps()
    if isinstance(a, Record) and isinstance(b, Record) and a.cls is b.cls:
        return Record(a.cls, {k: choose(condition, a.fields[k], b.fields[k]) for k in a.fields})
    if isinstance(a, Record) or isinstance(b, Record) or a.sort() != b.sort():
        raise Untranslatable("two branches give values of different types")
    return a if a.eq(b) else z3.If(condition, a, b)


def divided(a: Term, b: Term, *, is_rest: bool) -> Term | None:
    """Return `a // b` or `a % b`, or None if the divisor is not a positive constant.

    Each path can have its own constant. z3 division is Euclidean. It equals Python's only for a
    positive divisor.
    """
    count_steps()
    if z3.is_int_value(b) and b.as_long() > 0:
        return a % b if is_rest else a / b
    if not z3.is_app_of(b, z3.Z3_OP_ITE):
        return None
    condition, *choices = b.children()
    first, second = (divided(a, choice, is_rest=is_rest) for choice in choices)
    return None if first is None or second is None else z3.If(condition, first, second)


def shape(value: Value) -> Any:
    """Return the type of a value. The proof of a loop keeps the rules of the first type."""
    count_steps()
    if isinstance(value, Record):
        return value.cls, {key: shape(part) for key, part in value.fields.items()}
    return str(value.sort())


def merge(paths: list[tuple[tuple[Term, ...], Value]]) -> Value:
    result = paths[-1][1]
    for conditions, value in reversed(paths[:-1]):
        result = choose(all_of(conditions), value, result)
    return result


def all_of(conditions: tuple[Term, ...]) -> Term:
    return conditions[0] if len(conditions) == 1 else z3.And(*conditions)


def under(conditions: tuple[Term, ...], claims: list[Term]) -> list[Term]:
    """Return what the goals of one path say about each input."""
    count_steps(len(claims))
    return [z3.Implies(all_of(conditions), c) for c in claims] if conditions else claims


def join(paths: list[Outcome], *, is_everything: bool) -> list[Outcome]:
    """Make one path from all paths that continue, so the rest of the function runs one time.

    Without this, each `if` makes the work two times longer. Names with different types need
    separate paths.
    """
    if len(paths) < 2:
        return paths
    env: Env = dict.fromkeys((name for path in paths for name in path.env), MISSING)
    names = [n for n in env if all(path.env.get(n, MISSING) is not MISSING for path in paths)]
    first, *others = [[shape(path.env[name]) for name in names] for path in paths]
    if any(other != first for other in others):
        return paths
    env |= {n: merge([(path.conditions, path.env[n]) for path in paths]) for n in names}
    # If these are all paths, then the condition of one of them is always true.
    reached = () if is_everything else (z3.Or(*[all_of(path.conditions) for path in paths]),)
    return [Outcome("next", env, None, reached)]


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

        This is sound because a case passes only if every goal is proved.
        """
        known = (*self.premises, *self.claimed)
        count_steps(len(known))
        if any(claim.eq(other) for other in known):
            return
        goal = Goal(name, where, known, claim, origin, self.is_inside_loop, is_result, path)
        self.goals.append(goal)
        self.claimed.append(claim)

    def require_type(self, name: str, where: str, tp: Any, value: Value) -> None:
        for rule in rules_of(tp, value):
            title = f"{name}: {rule.name}" if rule.name else name
            self.require(title, where, rule.claim, rule.origin)

    # Expressions

    def expr(self, node: ast.expr, env: Env, module: Module) -> Value:
        count_steps()
        try:
            return self._expr(node, env, module)
        except z3.Z3Exception as error:
            raise reject(node, module, "types do not match") from error

    def number(self, node: ast.expr, env: Env, module: Module) -> Term:
        value = self.expr(node, env, module)
        if isinstance(value, Record) or not z3.is_int(value):
            raise reject(node, module, "expected an int")
        return value

    def truth(self, node: ast.expr, env: Env, module: Module) -> Term:
        value = self.expr(node, env, module)
        if isinstance(value, Record) or not z3.is_bool(value):
            raise reject(node, module, "expected a bool")
        return value

    def _expr(self, node: ast.expr, env: Env, module: Module) -> Value:
        match node:
            case ast.Constant(value=int() | str() as constant):
                return constant_term(constant)
            case ast.Name(id=name) if name in env:
                if env[name] is MISSING:
                    raise reject(node, module, "this name has no value on one path")
                return env[name]
            case ast.Name() | ast.Attribute() if is_global(node, module):
                return constant_term(read_constant(node, module))
            case ast.Attribute(value=owner, attr=name):
                record = self.expr(owner, env, module)
                if isinstance(record, Record) and name in record.fields:
                    return record.fields[name]
            case ast.UnaryOp(op=ast.Not(), operand=operand):
                return z3.Not(self.truth(operand, env, module))
            case ast.UnaryOp(op=ast.USub(), operand=operand):
                return -self.number(operand, env, module)
            case ast.BoolOp(op=op, values=values):
                return self._bool_op(op, values, env, module)
            case ast.IfExp(test=test, body=body, orelse=orelse):
                condition = self.truth(test, env, module)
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
                return z3.And(*terms)
            case ast.BinOp():
                return self._arithmetic(node, env, module)
            case ast.Call(func=ast.Name(id=name)) if name not in env:
                return self._call(node, name, env, module)
        raise reject(node, module, "not in the supported subset")

    def _bool_op(self, op: ast.boolop, values: list[ast.expr], env: Env, module: Module) -> Term:
        is_and = isinstance(op, ast.And)
        terms: list[Term] = []
        for value in values:  # later operands run only if the earlier ones did not decide
            with self.assuming(*[t if is_and else z3.Not(t) for t in terms]):
                terms.append(self.truth(value, env, module))
        return z3.And(*terms) if is_and else z3.Or(*terms)

    def _compare(self, a: ast.expr, op: ast.cmpop, b: ast.expr, env: Env, module: Module) -> Term:
        if type(op) in COMPARE:
            return COMPARE[type(op)](self.number(a, env, module), self.number(b, env, module))
        x, y = self.expr(a, env, module), self.expr(b, env, module)
        if isinstance(x, Record) or isinstance(y, Record) or x.sort() != y.sort():
            raise reject(a, module, "these values cannot be compared")
        if isinstance(op, ast.Eq | ast.NotEq):
            return x == y if isinstance(op, ast.Eq) else x != y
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
                if (result := divided(a, b, is_rest=isinstance(node.op, ast.Mod))) is not None:
                    return result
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
            record = Record(target, dict(bound))
            self.require_type(f"{name} is valid", where, target, record)
            return record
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
            with self.assuming(choice):
                before = len(self.claimed)
                for end in self.block(body, env, module):
                    ends.append(replace(end, conditions=(choice, *end.conditions)))
                claims += under((choice,), self.claimed[before:])
        return ends, claims

    def _after(
        self, ends: list[Outcome], known: list[Term], rest: list[ast.stmt], module: Module
    ) -> list[Outcome]:
        """Run the statements after an `if`, and return all complete paths."""
        complete = [end for end in ends if end.kind != "next"]
        self.claimed += known  # also for the statements after an outer `if`
        for path in join([end for end in ends if end.kind == "next"], is_everything=not complete):
            with self.assuming(*path.conditions):
                before = len(self.claimed)
                tails = self.block(rest, path.env, module)
                claims = self.claimed[before:]
            self.claimed += under(path.conditions, claims)
            complete += [
                replace(tail, conditions=(*path.conditions, *tail.conditions)) for tail in tails
            ]
        return complete

    def returned(self, function: Any, body: list[ast.stmt], env: Env) -> Value:
        outcomes = self.block(body, env, Module(function.__module__).inside(function))
        if any(o.kind != "return" for o in outcomes):
            raise Untranslatable(f"{function.__name__}: a path ends without a return value")
        return merge([(o.conditions, typing.cast(Value, o.value)) for o in outcomes])

    def checked_call(self, function: Any, env: Env, where: str, name: str) -> Value:
        """Require the declared type of each argument, and run the function."""
        types = function_types(function)
        for parameter, value in env.items():
            self.require_type(f"{name}({parameter}) type", where, types[parameter], value)
        return self.call(function, env)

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
        self.require_type(f"{function.__name__} return type", where, returns, result)
        return result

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
            self.require_type(f"{function.__name__} return type", where, types["return"], result)
            return result

        return Loop(iterable, element, {n: setup[n] for n in carried}, step, finish)
