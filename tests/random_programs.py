"""Write random programs in the supported subset, and change them a little."""

import ast
import copy
import random

# Names that are also used inside py-fv, or that are easy to confuse.
NAMES = ("item", "item", "item", "total", "x", "loop_item", "value", "result", "self")
SMALL = range(-3, 4)
LIMITS = (-1, 0, 1, 2)


class Programs:
    """Generates a module with helper functions, dataclasses and one function `f`."""

    def __init__(self, seed: int) -> None:
        self.random = random.Random(seed)
        self.classes: list[str] = []
        self.helpers: list[str] = []
        self.valid: dict[str, int] = {}

    def pick(self, *options: str) -> str:
        return self.random.choice(options)

    def different(self, count: int) -> list[str]:
        """Return names that are all different. `item` is the most common one."""
        names = self.random.sample(NAMES, len(NAMES))
        return list(dict.fromkeys(names))[:count]

    def number(self, names: list[str], depth: int = 2) -> str:
        r = self.random
        if depth == 0 or r.random() < 0.3:
            return r.choice([*names, *names, str(r.choice(LIMITS))])
        a, b = self.number(names, depth - 1), self.number(names, depth - 1)
        forms = [f"({a} + {b})", f"({a} - {b})", f"min({a}, {b})", f"max({a}, {b})"]
        forms += [f"({a} if {self.truth(names, depth - 1)} else {b})", f"({a} // 2)", f"({a} % 3)"]
        forms += [f"{name}({a})" for name in self.helpers]
        forms += [f"{name}({a}).n" for name in self.classes]
        return r.choice(forms)

    def truth(self, names: list[str], depth: int = 2) -> str:
        r = self.random
        a, b, c = (self.number(names, max(depth - 1, 0)) for _ in range(3))
        less, same = self.pick("<", "<=", ">"), self.pick("==", "!=", ">=")
        if depth == 0 or r.random() < 0.4:
            return self.pick(f"{a} {less} {b}", f"{a} {same} {b}", f"{a} {less} {b} {same} {c}")
        p, q = self.truth(names, depth - 1), self.truth(names, depth - 1)
        return self.pick(f"({p} and {q})", f"({p} or {q})", f"(not ({p}))")

    def module(self) -> str:
        r = self.random
        parts = [
            "from dataclasses import dataclass\nfrom typing import Annotated\n"
            "from annotated_types import Ge\n\ntype Nat = Annotated[int, Ge(0)]\n"
        ]
        for i in range(r.randint(1, 2)):
            types = self.pick("int", "Nat"), self.pick("int", "Nat")
            body = self.number(["a"], 1)
            parts.append(f"def h{i}(a: {types[0]}) -> {types[1]}:\n    return {body}\n")
            self.helpers.append(f"h{i}")
        for i in range(r.randint(1, 2)):
            parts.append(self.dataclass(f"C{i}", "\n".join(parts)))
            self.classes.append(f"C{i}")
        parts.append(self.loop() if r.random() < 0.5 else self.plain())
        return "\n".join(parts)

    def dataclass(self, name: str, before: str) -> str:
        """Write a dataclass that accepts at least one small number."""
        while True:
            rule = self.truth(["self.n"], self.random.randint(0, 2))
            if self.random.random() < 0.4:  # a rule that is true, but only if the call works
                call = self.pick(*self.helpers, *self.classes, *self.classes, *self.classes)
                part = f"{call}(self.n)" + (".n" if call in self.classes else "")
                rule = self.pick(f"{part} == {part}", f"{part} == {part} or {rule}", rule)
            text = (
                f"@dataclass(frozen=True)\nclass {name}:\n    n: {self.pick('int', 'Nat')}\n\n"
                f"    def __post_init__(self) -> None:\n        assert {rule}\n"
            )
            space: dict[str, object] = {}
            exec(f"{before}\n{text}\ngood = {name}", space)
            for number in SMALL:
                try:
                    space["good"](number)  # type: ignore[operator]
                except AssertionError:
                    continue
                self.valid[name] = number
                return text

    def result(self, names: list[str]) -> str:
        """Often a number with a limit, so that a small change matters for few inputs."""
        a, b = self.number(names, 1), self.number(names, 1)
        cut = f"{a} if {self.truth(names, 0)} else {b}"
        return self.pick(f"max({a}, {b})", f"min({a}, {b})", cut, self.number(names))

    def plain(self) -> str:
        first, second = self.different(2)
        box = self.pick(*self.classes)
        names = [f"{first}.n", second]
        lines = [f"def f({first}: {box}, {second}: {self.pick('int', 'Nat')}) -> int:"]
        if self.random.random() < 0.5:
            lines.append(f"    if {self.truth(names, 1)}:")
            lines.append(f"        return {self.result(names)}")
        lines.append(f"    return {self.result(names)}")
        return "\n".join(lines) + "\n"

    def exact(self) -> str:
        """Write a function with only numbers and a `bool`, and with each kind of parameter."""
        self.helpers = ["h0"]
        types = ["int", "int", "Nat", "Small"]
        a, b, c = names = self.different(3)
        x, y, z, other, returns = self.random.choices(types, k=5)
        test = self.pick("flag", "not flag", f"flag and {self.truth(names, 1)}")
        lines = [
            "from typing import Annotated\nfrom annotated_types import Ge, Lt\n",
            "type Nat = Annotated[int, Ge(0)]\ntype Small = Annotated[int, Ge(-3), Lt(4)]\n",
            f"def h0(a: {other}) -> {self.pick('int', returns)}:",
            f"    return {self.number(['a'], 1)}\n",
            f"def f({a}: {x}, /, {b}: {y}, *, flag: bool, {c}: {z}) -> int:",
            f"    if {test}:\n        return {self.result(names)}",
            f"    return {self.result(names)}",
        ]
        return "\n".join(lines) + "\n"

    def loop(self) -> str:
        r = self.random
        other, each, count, box = self.different(4)
        item = self.pick("int", "Nat", *self.classes)
        now = f"{each}.n" if item in self.classes else each
        cls = self.pick(*self.classes)
        names = [now, other, count, f"{box}.n"]
        lines = [
            f"def f(xs: tuple[{item}, ...], {other}: int) -> int:",
            f"    {count} = {r.choice(LIMITS)}",
            f"    {box} = {cls}({self.valid[cls]})",
            f"    for {each} in xs:",
        ]
        if r.random() < 0.3:
            lines += [f"        if {self.truth(names, 1)}:", "            continue"]
        if r.random() < 0.8:
            amount = self.pick(now, self.number(names, 1))
            lines.append(f"        {count} {self.pick('=', '+=')} {amount}")
        if r.random() < 0.6:
            new = self.pick(cls, cls, cls, *self.classes)
            lines.append(f"        {box} = {new}({self.number(names, 1)})")
        lines.append("        pass")
        lines.append(f"    return {self.result([other, count, f'{box}.n'])}")
        return "\n".join(lines) + "\n"


OPERATORS: tuple[tuple[type[ast.AST], ...], ...] = (
    (ast.Add, ast.Sub),
    (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq),
    (ast.And, ast.Or),
)


def kind(node: ast.expr, boxes: set[str]) -> str:
    match node:
        case ast.Compare() | ast.BoolOp() | ast.UnaryOp(op=ast.Not()):
            return "truth"
        case ast.Name(id=name) if name in boxes:
            return "box"
        case ast.Call(func=ast.Name(id=name)) if name.startswith("C"):
            return "box"
        case ast.IfExp(body=body):
            return kind(body, boxes)
    return "number"


def change(function: ast.FunctionDef, seed: int) -> None:
    """Change one operator, or replace one expression by another one of the same kind."""
    r = random.Random(seed)
    nodes = [n for statement in function.body for n in ast.walk(statement)]
    boxes = {n.value.id for n in nodes if isinstance(n, ast.Attribute) if type(n.value) is ast.Name}
    loop = next((s for s in function.body if isinstance(s, ast.For)), None)
    if loop:  # change the loop or the part after it, but use the loop variable only in the loop
        start = function.body.index(loop)
        inside_loop = r.random() < 0.7
        part_to_change = loop.body if inside_loop else function.body[start + 1 :]
        nodes = [n for statement in part_to_change for n in ast.walk(statement)]
        nodes += [ast.Name(a.arg, ast.Load()) for a in function.args.args if a.arg != "xs"]
    places = [
        (node, key, i)
        for node in nodes
        for key, field in ast.iter_fields(node)
        for i, part in enumerate(field if isinstance(field, list) else [field])
        if isinstance(part, ast.expr | ast.operator | ast.cmpop | ast.boolop)
        and key not in ("func", "iter", "target", "targets")
    ]
    if not places:  # the loop does nothing
        return
    node, key, i = r.choice(places)
    old = getattr(node, key)
    part = old[i] if isinstance(old, list) else old
    new: ast.AST = part
    for group in OPERATORS:
        if isinstance(part, group):
            new = r.choice(group)()
    if isinstance(part, ast.expr):
        same = [
            n
            for n in nodes
            if isinstance(n, ast.expr)
            and kind(n, boxes) == kind(part, boxes)
            and not isinstance(getattr(n, "ctx", None), ast.Store)
            and not (isinstance(n, ast.Name) and n.id not in NAMES)  # the name of a function
        ]
        other_names = [n for n in same if isinstance(n, ast.Name) and ast.dump(n) != ast.dump(part)]
        inside: list[ast.AST] = [n for n in ast.walk(part) if n in same and n is not part]
        options: list[ast.AST] = [*same]
        if isinstance(part, ast.Name) and other_names:
            options = [*other_names]
        elif inside and r.random() < 0.7:  # `max(a, 0)` and `C(a).n` become `a`
            options = inside
        new = copy.deepcopy(r.choice(options))  # the original can contain the changed place
    if isinstance(old, list):
        old[i] = new
    else:
        setattr(node, key, new)


def pair(seed: int) -> str:
    """Return a module with two similar functions: `model` and `code`."""
    return with_two_versions(Programs(seed).module(), seed)


def exact_pair(seed: int) -> str:
    """Return the same for a function with only numbers and a `bool`."""
    return with_two_versions(Programs(seed).exact(), seed)


def with_two_versions(source: str, seed: int) -> str:
    tree = ast.parse(source)
    for name in ("model", "code"):
        function = ast.parse(source).body[-1]
        assert isinstance(function, ast.FunctionDef)
        if name == "code":
            for step in range(1 + seed % 2):
                change(function, seed * 7 + step)
                function = ast.parse(ast.unparse(function)).body[0]
                assert isinstance(function, ast.FunctionDef)
        function.name = name
        tree.body.append(function)
    del tree.body[-3]
    return ast.unparse(tree) + "\n"
