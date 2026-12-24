# Design: a general subset of Python

Status: proposal. No part of this design is in the code yet, except the [benchmark](../benchmarks/README.md).

## 1. The problem

py-fv can read less than 1% of the typed functions that contain logic in public packages:

| Typed functions with a result and with logic | Number | py-fv can read |
| --- | --- | --- |
| 53 packages for development | 25,120 | 0.24% to 0.52% |
| 50 packages for evaluation | 18,051 | 0.02% to 0.27% |

About half of these functions have no side effects. They are the target of this design. Functions with input or output, locks or shared state stay outside. TLA+ and tests cover them.

We cannot reach this target with more special cases in `translate.py`. There are two reasons:

1. **Python can raise.** Today, py-fv has no value for "this call raises". So it must reject each operation that can fail.
2. **Each feature interacts with all others.** The translator converts syntax directly to solver terms. A new type changes comparisons, `if`, arithmetic, calls and loops at the same time. Each of these places can contain a soundness error.

## 2. Architecture

```
source text ──▶ reader ──▶ IR ──┬──▶ encoder ──▶ goals ──▶ z3 and cvc5
                                ├──▶ interpreter ──▶ comparison with CPython
live objects ──▶ linker         └──▶ TLA+ printer
```

- The **reader** converts text to a small typed intermediate representation (IR). It imports nothing. So the benchmark can run the real reader on any package.
- The **linker** compares the live objects with the text. It contains the rules of section 5.1 of the [main design](DESIGN.md#51-text-and-program).
- The **encoder** converts the IR to solver terms.
- The **interpreter** runs the IR on normal Python values. It exists only for tests.

The encoder and the interpreter use one table of operations (section 4). Today, only the encoder exists, and there is no second reading of the program to compare it with.

## 3. The IR

### 3.1 Outcomes

A function does not return a value. It gives one **outcome**:

```
outcome ::= normal(value) | raised(exception class)
```

The main goal becomes: for each valid input, the code and the model give the same outcome.

```math
\forall x \in D:\quad \mathrm{outcome}_{code}(x) = \mathrm{outcome}_{model}(x)
```

Two normal outcomes are equal if the values have the same type and are equal. Two raised outcomes are equal if they have exactly the same class. A subclass is a different class: if the code raises `KeyError` and the model raises `LookupError`, the proof fails. The IR does not contain the message of an exception.

The type is a part of the comparison because `True == 1` and `1 == 1.0` are true in Python.

### 3.2 Values

An expression has a static type. The IR uses these types:

```
type ::= None | bool | int | str | float | enum(class, members) | record(class, fields)
       | tuple[type, ...] | Sequence[type] | dict[type, type] | type "|" type
```

A value of a union is a list of alternatives. Each alternative has a condition, a type and a solver term. For example, `limit: int | None` has two alternatives:

| Condition | Type | Term |
| --- | --- | --- |
| `limit_is_none` | `None` | |
| `not limit_is_none` | `int` | `limit` |

`x is None` and `isinstance(x, C)` select alternatives. The solver sees only simple sorts such as `Int` and `String`. One solver sort for all Python values would be simpler, but it hides the types from the solvers.

### 3.3 Enums

An enum has a fixed number of members. So the solver sees a member as a small number, and it can decide each question about it. Three rules are necessary:

- Two names with the same value are one member. Python calls the second name an alias.
- A member of a `StrEnum` is equal to its text, but a member of an `Enum` is not. So the comparison with a `str` or an `int` depends on the base class. The truth value also depends on it.
- An outcome contains the enum type. If the code returns `Color.RED` and the model returns `"red"`, the proof fails, also for a `StrEnum`.

An enum has a metaclass, and the present rules reject this. So the linker needs a new check: it compares the name and the value of each member with the text. At first, it rejects `Flag`, and each enum with methods or with a value that is not a constant.

### 3.4 Sequences

`Sequence[T]` promises less than `tuple[T, ...]`. The value can be a list, a tuple or a class of the user. So the reader accepts only a `for` loop over it at first. It rejects `==`, because `[1] == (1,)` is false, and it rejects a `Sequence` as a result.

### 3.5 Sorting

A complete theory of sorting is difficult for the solvers. So `sorted` is an unknown function for them, with one property. The results are equal if both sides sort the same items in the same order, with the same `reverse` and with an equal key for each item. This is correct because `sorted` is deterministic. The order of the input matters, because `sorted` keeps the order of items with equal keys.

- The key must be a pure function that gives an `int`, or a tuple of `int` values with a fixed length. It must not raise an exception.
- The result has the same length as the input.
- A loop that replaces `sorted` stays open. For example, the code finds the best item in a loop, and the model uses `sorted(items, key=f)[0]`.

`min(items, key=f)` and `sorted(items, key=f)[0]` give the same item. But for an empty input, the first raises `ValueError` and the second `IndexError`. So they are not equal without a check for the empty input.

### 3.6 Statements

- Each step does one operation, and the order is explicit. So `f(a(), b())` has the same evaluation order as Python.
- An operation that can fail has two exits: the next step, or an exception.
- `try` and `except` connect the second exit with a handler.
- A list can change only while it is local and no other name refers to it. Then the IR replaces the change with a new value.

## 4. The soundness contract

`PROVED` is correct if these six conditions are true. Each condition has its own evidence.

| | Condition | Evidence |
| --- | --- | --- |
| C1 | **Link.** Python runs exactly the text that py-fv read. | The linker. Tests that change programs. |
| C2 | **Reader.** The IR of a function gives the same outcome as the function in CPython. | The interpreter and CPython run the same random programs and inputs. |
| C3 | **Encoder.** For each operation, the solver term has the same outcome as the interpreter. | One test for each row of the table of operations. |
| C4 | **Goals.** If all goals are true, then the outcomes are equal for all inputs. | A written proof, by induction for loops. |
| C5 | **Solvers.** A goal is true if both solvers prove it. | Two independent solvers. |
| C6 | **Closed by default.** The reader reads each line of a function, and rejects all that it does not know. | mypy checks that each `match` over the IR is complete. |

### 4.1 One table of operations

Each operation has exactly one row:

| Column | Example for `a // b` |
| --- | --- |
| Types | `int, int -> int` |
| Python | `operator.floordiv` |
| Raises | `ZeroDivisionError` if `b == 0` |
| Solver term | `If(b > 0, a div b, (-a) div (-b))` |

One test reads this table. For each row, it compares the solver term with the Python function:

1. on all combinations of a small set of difficult values, such as `-1`, `0`, `""` and `True`
2. on random values
3. on Python 3.12, 3.13 and each new version

**A row without this test cannot exist.** So a new feature cannot enter the subset without evidence. This rule is the main reason for the IR.

The first condition of C6 comes from a real error. The present translator did not read a line after `return`. A `global` in such a line changes the function, so py-fv proved a wrong program.

### 4.2 What the contract does not include

- Time, memory, `RecursionError` and `MemoryError`.
- The identity of objects, except `is None`, `is True`, `is False` and enum members.
- A `Sequence` with its own iteration, or a list that changes during the call. The caller must give a normal list or tuple that stays the same.
- The limit of 4,300 digits for a conversion between `int` and `str`.
- The message, the cause and the traceback of an exception.

The reader rejects code that makes one of these visible, for example `str(error)`.

### 4.3 Known differences between Python and the solvers

| Python | Solvers | Decision |
| --- | --- | --- |
| A character is a code point up to 0x10FFFF. | SMT-LIB ends at 0x2FFFF. | Support operations that only compare characters. Reject `ord` and `<` for `str`. |
| `nan != nan`, but `(nan,) == (nan,)` can be true. | Two different equalities. | Reject `==` for containers with `float`. |
| `sum` of `float` values uses a compensated algorithm since Python 3.12. | No such operation. | Reject `sum` for `float`. A loop with `+` is exact. |
| `Decimal` uses a context that the program can change. | No such operation. | Support `+`, `-`, `*` and comparisons only with an explicit precision. |
| A `dict` keeps the order of insertion. | Arrays have no order. | Support `get`, `in` and `d[k]`. Reject loops over a `dict` at first. |

## 5. Feasibility

We wrote 20 goals by hand with these encodings ([`probe.py`](../benchmarks/probe.py)). They use optional values, enums, exceptions, text, sequences, `sorted`, division by a variable, a `dict` and `float`. Both solvers gave the expected answer for each goal, in less than three seconds. Two examples:

- `limit and n > limit` instead of `limit is not None and n > limit`: refuted with `limit=0, n=1`.
- `prefix in name` instead of `name.startswith(prefix)`: refuted with `prefix="A", name="BA"`.

This does not show that large functions are fast. Text combined with loops is the largest risk. We did not test `sorted` against a loop.

## 6. Steps

The benchmark gives the order of the features for users. But exceptions and unions change the core, so they come first. Enums are rare in the benchmark (row 14 of 16). They still belong to step 2, because they need little work and no other feature.

| Step | Content |
| --- | --- |
| 0 | The benchmark and this contract. |
| 1 | IR, table and interpreter for the **present** subset. No new feature. The new translator replaces the old one. |
| 2 | Exceptions, `None`, unions, `isinstance`, enums, division by a variable. A `for` loop over `Sequence[T]`, with the same limits as the loop over a tuple. |
| 3 | `str`, and the comparison of a `StrEnum` with a text. |
| 4 | Sequences, `len`, `in`, index, comprehensions, all `for` loops over a parameter. `sorted`, if both sides use it. |
| 5 | Methods, properties, calls through a dot, default arguments, `match`. |
| 6 | `float`, `Decimal`, `dict`, dates. |

Each step must meet these conditions before the next one starts:

1. The contract tests pass on all supported versions of Python.
2. No wrong `PROVED` in 100,000 random programs that use the new features.
3. An external review finds no critical or high error.
4. The benchmark shows the new share for the evaluation packages.

In step 1, all examples must give the same verdicts as before.

### Limits that stay

- **Loops with a different structure.** The proof runs the loops of the code and the model in parallel. If one side has two loops and the other has one, py-fv needs a person or a smarter method. This is the main limit of the automation.
- **A loop instead of `sorted`.** Section 3.5 explains this. The code and the model must both use `sorted`.
- **`while`.** Termination is difficult to prove. A verdict for "equal if both stop" is weaker than `PROVED`. So `while` stays rejected until there is a clear name for this verdict.

## 7. Decisions

| Question | Answer | Status |
| --- | --- | --- |
| Must the code and the model raise the same exception class? | Yes, exactly the same class. py-fv ignores the message. | Decided |
| Is an exception for a valid input allowed? | Yes, if the model raises it too. Then the reviewer can see it in the model. | Proposal |
| Do we support mutable objects as parameters? | No. A change of an argument is a side effect. | Proposal |
| Do we extend `translate.py` during step 1? | No. Only soundness fixes. | Proposal |
