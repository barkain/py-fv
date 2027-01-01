# py-fv: proving Python code against a model

Status: draft v0.8. A first prototype exists. Section 10 lists what it covers.

## 1. Idea

For a critical function, a person writes the business logic twice:

1. **The model** is the simplest correct version. People review it. It never runs in production.
2. **The code** is ordinary production Python. It can be messy or optimized, and it changes often.

The checker proves that both return the **same result for every valid input**. On each code change it proves this again.

```
model.py  ── reviewed by people ──────────────┐
                                              ├─▶ translate ─▶ goals ─▶ z3 and cvc5 ─▶ merge or block
code.py   ── edited by developers ────────────┘
   │
   └─▶ your Python interpreter (unchanged, no build step)
```

The production code needs no decorators, contracts or proof annotations. It needs type hints only.

## 2. Goals and non-goals

Goals:

- **Every input, not examples.** Inputs are symbols that stand for all values of their types.
- **No compilation.** The checker is a static tool, like mypy. It does not change what runs.
- **Low friction.** Everything a developer writes is normal Python.
- **Fail closed.** Code outside the supported subset is rejected. It never passes silently.
- **Clear limits.** Section 8 lists everything that a proof relies on.

Non-goals:

- Verifying arbitrary Python.
- Replacing tests of databases, external APIs or code that calls the verified function.
- Memory, timing or security properties.

## 3. Writing a case

### 3.1 Types carry the input rules

```python
type Cents = Annotated[int, Ge(0)]


@dataclass(frozen=True, slots=True)
class Payment:
    paid: Cents
    refunded: Cents

    def __post_init__(self) -> None:
        assert self.refunded <= self.paid
```

A type is an **assumption** about the inputs of the checked function. Everywhere else it is a **goal**: the checker proves the type of each function argument, each return value, and each dataclass that the code or the model creates.

### 3.2 The model

One small function per business rule:

```python
def gift_used(left: Cents, balance: Cents) -> Cents:
    if balance >= left:
        return left
    return min(balance, max(0, left - 50))  # leave at least 50 cents for the card
```

The full example is in [`examples/models/checkout.py`](../examples/models/checkout.py), and its production code is in [`examples/shop/checkout.py`](../examples/shop/checkout.py).

### 3.3 Rules about the model

The model can be wrong too. An optional `rules` function states facts that must hold for each result:

```python
def rules(b: Bill, customer: Customer) -> bool:
    return b.discount <= b.subtotal and b.gift_used <= customer.gift_balance
```

The rules are proved once, on the model. The code has the same result, so they hold for the code too.

### 3.4 Registration

```toml
[tool.pyfv.cases.checkout]
code = "shop.checkout:checkout"
model = "models.checkout:bill"
rules = "models.checkout:rules"   # optional
```

`pyfv PROJECT` checks every case. The exit code is 0 only if all goals of all cases are proved.

A case can also say which methods it needs: `require = ["prove"]` (the default), `["test"]` for [generated tests](TESTS.md), or both. Each required method needs its own success.

## 4. How the proof works

### 4.1 Functions without a loop

The checker runs both functions on symbolic inputs. Each path gives a condition and a result. For each field of the result, the solvers look for an input where the code and the model differ. If both prove that none exists, the goal is proved.

After an `if`, the paths that continue become one path again. Each name then has the value "`a` if the condition is true, else `b`". So the rest of the function runs only one time, and a function with 100 independent `if` statements is not a problem. Two cases are different:

- **A name with a value on only one path** has no value after the `if`. On the other path, a use of this name is an error in Python. So py-fv rejects each later use, until the name gets a new value.
- **Names with different types on two paths**, for example objects of two classes, need separate paths. Then the rest of the function runs one time for each path.

### 4.2 Functions with a loop

The number of items is unknown, so the proof uses induction. The two loops run side by side:

| Goal | Claim |
| --- | --- |
| Before the loop | The running totals of both versions are equal and valid. |
| Each item | If the totals are equal and valid, they are still equal and valid after any valid item. |
| Result | Equal and valid totals give equal results. |

The invariant has two parts. The first part is always "both versions have equal totals", and nobody writes it. The second part is "the totals are valid". It comes from the types and the `assert` lines of the dataclass that holds the totals in the model. In the example, `Totals` states that the discount is never more than the subtotal. The proof of the checkout fails without this part. If the totals are plain variables, the second part is empty.

The totals are matched by name. The fields of a dataclass count as separate totals.

### 4.3 Order of the goals

Each goal can assume the goals before it on the same path. After an `if`, a goal of one branch is known only for the inputs that go through this branch. For example, the goal for `gift_used` can assume that `tax` is already equal. This makes later goals much easier for the solvers.

It is sound because a case passes only if every goal is proved. By induction over the order, no goal then depends on a false one. If a goal fails, the later goals of that path say nothing, so developers should fix the first failure first.

### 4.4 What a proof may assume

Every rule of a type is a goal for the code that creates a value. For a value that already exists, such as an input, the origin of the rule decides:

| Origin | Example | For an existing value |
| --- | --- | --- |
| Type annotation of the value | `paid: Cents` | Assumed. The callers must respect it (section 8). |
| `assert` that Python runs | `assert self.discount <= self.subtotal` | Assumed. If it is false, Python does not create the value (section 8). |
| Type annotation used inside an `assert` | The return type of a helper function | Never assumed. It stays a goal, because nobody checks it. |

An object of a subclass is also a valid value for Python. But the subclass can have its own `__post_init__`, so the `assert` of the first class does not run. py-fv rejects a dataclass if the program has a subclass of it.

An `assert` of a type can call a function that the code calls too. Then the type promises the result of this function, and nothing compares it with the model. The same is true for a [constant](#constants) in such an `assert`, and for a function or a constant that both sides use directly. In these cases, the output contains `Not compared, because both sides use it` with the name.

The same rules apply to the TLA+ operator of a dataclass, such as `ValidJob`. First it compares the value with a set of records, so the value must have exactly the fields of the class, with the correct types. After that, it contains only what is true for every existing value, because a specification can use it to select states. The other goals must be proved first.

The rules of a model are a function too. So each argument must have the type of its parameter, as for all other calls. py-fv adds these goals.

A loop must not change the type of a running total, because the proof uses the rules of the first type for all items.

### 4.5 Two solvers

z3 and cvc5 both solve every goal. They are separate programs from separate teams. Both get the same SMT-LIB text.

z3 writes this text, and could make a mistake in it. So py-fv reads each text again, and z3 must prove that the result is equivalent to the goal. If it cannot, the case is not translatable.

| z3 and cvc5 | Verdict | CI |
| --- | --- | --- |
| Both prove the goal | Proved | pass |
| One proves it, the other refutes it | Conflict: one solver is wrong | fail |
| At least one refutes it, none proves it | Refuted, with values that break the claim | fail |
| Anything else, such as a timeout | Open | fail |

cvc5 runs in a process of its own, because it can continue to work after its time limit. The checker then stops this process, and the goal stays open.

There is no option to accept only one solver. Code outside the subset never reaches the solvers. Its verdict is "not translatable", and CI fails.

A refuted goal inside a loop needs care. Its example starts from arbitrary totals, and real inputs might never reach them. Then the model needs one more `assert` about its totals.

For a program, py-fv also gives the values of a refuted goal in an exact form, the [witness](REPORT.md#the-witness-of-a-failed-goal). It is a candidate only if it is a complete input for the types of the model, and if the goal fails when z3 calculates it with these values.

## 5. The supported subset

| Area | Supported | Rejected |
| --- | --- | --- |
| Types | `int`, `bool`, `Literal` strings, `Annotated` int limits, [enums](#enums), frozen dataclasses, [`X \| None`](#values-that-can-be-none), `tuple[X, ...]` as a parameter to loop over | `float`, `Decimal`, free `str`, lists, dicts, sets, all other unions |
| Statements | Assignment, `+=` and similar, `if`, `return`, `continue`, one `for` loop over a parameter | `while`, `break`, `return` inside a loop, `try`, `with`, nested or repeated loops, a line that never runs |
| Expressions | `+ - *`, comparisons, `and or not`, conditional expressions, `min` and `max` of two values, field access | Attribute assignment, comprehensions, lambdas |
| Division | `//` and `%` by a positive constant | `/`, and division by a variable |
| Calls | Plain, typed, non-recursive functions without decorators, and dataclass constructors | Methods, generators, all other library calls, a function with the name of a local variable |
| Definitions | Functions and classes at the top level of a module | Nested functions and classes, metaclasses, other class decorators, field names that Python already uses, such as `__class__` and `mro`, `InitVar`, `ClassVar`, base classes and subclasses, a class that the program changes later, `eq=False` |
| [Constants](#constants) of a module, also in the limits of a type | A number, a `bool`, a text, a member of an enum, `None`, another constant, and `+ - * **` of numbers | All other values, for example a `float`, a tuple, and a value from a call, a file or the environment |

**Limit:** a proof has at most 200,000 steps. A step is one expression in the source, or one fact that a goal can assume. The example `checkout` needs about 2,000 steps. The number is the same on each computer. py-fv reads a helper again for each call. So if each helper calls the next one two times, ten levels of helpers need about 1,000 times the work. Above the limit, the result is `NOT TRANSLATABLE`.

### 5.1 Text and program

A proof is about text. It is true for the program only if Python runs exactly this text. py-fv uses three rules for this:

1. **After the import, a proof runs no code of the project.** Such code can change the program. Section 5.2 explains how py-fv enforces this rule.
2. **Each name has one meaning.** A name needs exactly one definition, at the top level of its file. Python must use the object from this definition. If another module replaces a function, py-fv rejects the case. py-fv compares the complete object and not only its name.
3. **py-fv records each file that it reads for a proof.** A proof depends only on these files, so they are the complete meaning of the model. Python decides which file an `import` loads, so py-fv looks at the loaded modules. A file can use another file only through its own `import` statements.

The object can have more parts than the text. For example, a program can add default values to a function later. py-fv rejects this.

py-fv also rejects a line that never runs, for example a line after `return`. The translation does not read it, but it can change the function: a `global` in such a line makes a local name global.

#### Constants

A function can use `LIMIT` or `settings.LIMIT`. For such a name, three things must agree:

- **The text gives the value.** py-fv calculates it from the source: `LIMIT = 24 * HOUR` is a constant, and `LIMIT = int(os.environ["LIMIT"])` is not. A proof with a value from the environment would be about one computer only.
- **Python has the same value after the import**, with the same type. So `1` and `True` are different.
- **The name is global in the function.** Python decides this for the complete function. If one path gives a value to a local name `LIMIT`, then `LIMIT` never means the constant, also on the other paths.

Write the number in the model again. Then a wrong number in the code refutes the proof. If both sides use the same constant, nothing compares it, and the output says so. This includes a constant that gives the value of another one: for `PRICE = 2 * LIMIT`, the output also names `LIMIT`. The limits in a type annotation are not in this list, because they are a part of the specification.

**Limit:** a program can change a constant after the import, in the same way as it can replace a function. If a function of the same file does this with `global`, py-fv rejects the constant. But py-fv does not see an assignment in another module, for example `settings.LIMIT = 7` in a function that reads the command line. Give such a value to the function as a parameter.

#### Values that can be None

A value of the type `X | None` has two parts in a proof: a condition that it is `None`, and a value of the type X. `Optional[X]` is the same type.

- **Each use of the value is a goal.** For `x + 1`, `x < 5` or `job.size`, both solvers must prove that the value is not `None` at this place. If the code forgets the case, this goal is refuted, and the output shows `x=None`. The same rule applies to an argument, a field or a result with a type that does not permit `None`.
- **A comparison removes the case.** After `if x is None: return 0`, py-fv knows that `x` has the type X. This also works with `is not None`, `== None`, `and`, `or`, `not` and a conditional expression.
- **A model cannot hide a limit.** The limits of X are true for each value except `None`. If X has no value at all, for example because its limits contradict each other, py-fv rejects the type.
- **The results must have the same case.** First, the code and the model must return `None` for the same inputs. For a dataclass, each field is then one more goal.

Not supported yet:

- **A `bool | None` as a condition**, such as `if flag:`. Python accepts it, and `None` is then false. But `a and b` can return `None` too. Compare the value with `None` first.
- **A loop total that can be `None`.** An item of the tuple can have such a type.
- **A TLA+ operator.** TLC stops if a specification compares a number with a text, so there is no simple form for `None`.
- **A default value** of a parameter, also `= None`.

#### Enums

For the solvers, an enum is a type that contains only its members. So they know that no other value exists, and that a member is not equal to a number, to a text or to a member of another enum.

```python
class Status(Enum):
    OPEN = "open"
    PAID = "paid"
    VOID = auto()
```

A function can use the type `Status`, and compare a value with `Status.OPEN`. Here, `is` means the same as `==`, because each member exists one time. Two names with equal values are one member, as in Python.

- **The base** can be `Enum`, `StrEnum`, `IntEnum`, or `str, Enum` and `int, Enum`. The only supported decorator is `unique`.
- **A value** must be a constant or `auto()`. py-fv makes the enum again from these values, and compares it with the one in the program. So it finds a member that the program changes during the import.
- **Methods** are permitted, but a proof cannot call them. py-fv rejects a method that can change the members or the comparison, for example `__eq__`, `__init__` and `_missing_`.

**No goal contains the value of a member.** If `PAID = "paid"` becomes `PAID = "payed"`, the proof does not change. But with `--base`, the output says `MODEL CHANGED`, if the model uses this enum.

Not supported yet: `Flag`, `status.value`, `status.name`, `Status("open")`, a comparison of a `StrEnum` with a text, an order such as `<`, `if status:`, and a TLA+ operator.

#### Facts and types

A fact about an object is valid only during one proof. The next call of `prove` reads the program again.

A type in quotes needs more care. Python looks for its names in the module that uses the type. For the value of an alias, this can be another module than the one that contains the text. `typing` can also share one text between two modules. So py-fv accepts quotes only around the complete type of a parameter, a result or a field: `n: "tuple[Cents, ...]"`, but not `n: tuple["Cents", ...]`.

py-fv reads the names, the namespaces and the annotations of the program only if they have the exact types of Python, such as `dict` and `str`. A subclass can have its own methods, and these could give each reader another answer.

Python stores the types of a dataclass in more than one place: in the class, in its fields and in its `__init__`. Each library can read another one of them. For example, a library for data validation can use `typing.get_type_hints`. So all these places must agree with the source file. If they do not, a proof could be about fewer inputs than the program accepts. For the same reason, py-fv rejects a function with a special attribute such as `__no_type_check__`.

These rules protect against errors, not against attacks. A worker imports the project (section 5.3), so a hostile project could change the translation in this worker.

`int` is unbounded in Python, so it maps exactly to ℤ. z3 division is Euclidean and Python's is floor division. They agree for a positive divisor, which is why other divisors are rejected.

Use integer minor units, such as cents, for money.

### 5.2 A proof runs no code of the project

Two layers protect this rule. Each layer has its own tests, which do not use the other one.

1. **py-fv calls nothing.** It does not evaluate annotations, class bodies or `type` statements. It reads them as a small language. Python computes the value of a `type` statement in a function, when something reads the value for the first time. py-fv compares this function with the source, and does not call it.
2. **A guard stops everything else.** During a proof, `sys.monitoring` reports the start of each Python function. The guard stops each function that does not belong to Python, py-fv or its libraries. A name proves nothing here, because a project chooses the names of its modules, files and functions. So the guard compares the code itself with the code of the trusted file. Python makes some functions without a file, for example the methods of a dataclass. The guard accepts the ones that already exist in the trusted modules when py-fv starts, and the ones that py-fv makes itself. If the guard stops a function, the case fails, also if a library catches the error. The guard also stops tracers, profilers and other monitors, because Python does not report the functions that they call.

An independent monitor in the tests checks layer 1 without the guard. Other tests break layer 1 on purpose, and check that the guard stops the code.

The Python function `prove` keeps the guard until the solvers finish. In the command `pyfv`, the solvers run in another process (section 5.3).

Each proof has its own z3 state, and a process makes only one proof at a time. So proofs in several threads do not change each other. They also do not become faster.

The guard has four limits:

- It sees Python functions. It does not see a function of a compiled extension.
- It does not see audit hooks (`sys.addaudithook`) and signal handlers.
- It works during the proof. The import itself must run the code of the project.
- It looks only at the thread of the proof. A thread that the project starts during the import continues to run.

### 5.3 The project never decides the verdict

The import of a project can change its complete process: the search path, the environment, the current folder, the output and the exit code. So the process with the project only translates. Another process, which never imports the project, decides and prints each verdict.

```
pyfv ─▶ checker ─▶ worker: imports the project, translates it ─▶ goals as SMT-LIB text
           │                                                              │
           └─▶ z3, cvc5 and TLC ─▶ verdict ◀──────────────────────────────┘
```

- **The command `pyfv`** only starts the checker, in the isolated mode of Python (`python -I`). This mode ignores the current folder and `PYTHONPATH`. So a file of the project with the name of a library, such as `tomllib.py`, cannot take the place of this library. The command itself uses only modules that are a part of the interpreter.
- **The checker** reads the registration and starts the workers. It runs both solvers and TLC, compares the versions, and prints the results as text or as [JSON](REPORT.md).
- **A worker** imports one version, translates its cases, and describes the files of the specification. Each worker starts with the same folder, environment and search path, so one version cannot change the other one. It writes its answer to a file as its last step.
- **Two workers translate each case.** The import of a project can depend on its process. For example, a package uses another file if `urllib.parse` is not there, or if a variable of the environment is set. So the first worker has the settings of py-fv, such as `-P` and `-B`, and it loads py-fv before the project. The second one is exactly the Python that started py-fv, with the same options and the same environment. It imports the project before py-fv. Both answers must be exactly equal. If they are not, the case is `NOT TRANSLATABLE`. This is also true for the proof with an [old model](CI.md).
- **Each side also has a worker of its own.** One module can change what another one means. For example, the code loads `rates.py`, and then the model does not find its own `legacy/rates.py`. So there is one more worker for each module of a case: it imports only the module of the code, only the one of the model, or only the ones of the model and its rules. It compares the function with itself, and this gives the meaning of the function: its goals and its files. This meaning must be the same in the worker with all modules. So a proof is about the code and the model as they are alone, and Python must be able to import each of them alone.
- **The models come first.** All processes share the databases, the services and the files outside of git. So production code could change what a model means, for example with a database. To prevent this, the complete check has a fixed order:
  1. The workers that import only a model of the checked version, or its rules, run at the same time. So nothing of the project ran before them.
  2. With `--base`, one worker then reads the models of the base version. It does not import the production code of this version.
  3. After they stop, the workers with production code run, also at the same time.
  4. For a changed model, the proof with the [old model](CI.md#the-old-model) runs. The old model must still use the same files as in step 2. If not, there is no statement about it.
  5. The generated tests run last, because only they call a function of the project.
- **No old bytecode.** Python does not notice each change of a file. So a worker always compiles the source of a project and of an installed package, and it writes no bytecode: a check changes no file of the project. A proof is about the source, so your program must not use older bytecode. This is possible if a tool replaces a file with another one of the same size and the same time in seconds. Then delete `__pycache__`. Only the standard library uses its bytecode, because py-fv never translates its functions. The project does not see this rule in the settings of Python.
- The checker accepts only a complete answer: each field must exist and have the correct type. The worker must also stop with the exit code 0. If the project stops the worker, also after its answer, the exit code of `pyfv` is 2.
- **The import changes nothing outside of its process.** The import of the code can write a file, for example a module from a template. Then the next worker perhaps loads this file, and nobody sees the file with which your program starts. So all workers must find the same state.
  - Python reports each action of Python code to an audit hook (`sys.addaudithook`), before the action. So py-fv knows each path that the import wants to change: a new, changed, moved or deleted file, a folder, a link, a mode or a time. It does not matter where the path is.
  - py-fv asks the file system for the state of this path before each action, and also after the import. This state contains the type, the mode, the owner, the size, the times of the last change, and the inode, but not the time of the last access. This is also true for a named pipe. Only a device has no times there, because other programs use it too. So each action that is not a normal write is a change of a device. py-fv looks at the real path, without links and `..`. If the state is different, there is no verdict and the exit code is 2. The rule is strict: the same text again, one line in a log file, and a file for a short time are also changes.
  - An action without an effect is not a change, for example `mkdir` for a folder that exists. Two other actions are free. Python itself can write bytecode: py-fv looks for the function of Python that does this, and the name of a file or a folder is not enough. And `tempfile` can make new files and folders in the folder for temporary files.
  - Python does not report each new file, for example the one of `os.mkfifo`. So the checker also compares the names and the inodes of all files of the project, before the first worker and after the last one. It ignores only `.git` and bytecode files. This finds a file that appears, disappears or is replaced, also if another tool did it at this time. A generated test and a replay compare them again after the import, before the first call. If a program can use a folder of the project but cannot list it (for example with the mode `0o300`), there is no verdict, because a new file there stays unknown.
  - If the import starts another program or a second process, there is also no verdict. Python does not report what this program does.

  The rule is for each worker, also for a replay, for a generated test, for the base version and for the proof with an old model. A thread of the project can continue after the import. So for a proof, the rule stays until the worker writes its answer. Before the last comparison, the worker also writes the text that still waits in the standard streams, because a project can replace them by a file. For a replay and a test, it ends before the call of a function, because a function can write a file. If the models of the base version break the rule, the check stops with the exit code 2, because the production code then starts in another state. The registration that planned the run is also the one that py-fv compares with the base version.
- An error in one case does not change the verdicts of the other cases.
- The standard output contains only the results of the checker. The output of the project goes to the standard error.

`tests/test_process.py` tests these rules. One test looks at the loaded modules of the checker after a run. The other tests contain projects that change their process on purpose.

Six limits stay:

- A proof is about the files that Python loads. py-fv rejects a production function from an installed package. It also rejects each file from an installed copy of the project. But the code can use functions of another installed package, and its version belongs to the environment.
- Python itself can load files before py-fv starts, for example `sitecustomize.py` and the `.pth` files of installed packages. These files belong to the environment.
- Your program can start in another way than all workers. For example, it loads other modules before it imports a function, or it has another environment, `sys.path` or `sys.argv`, other options of Python, or other streams: py-fv writes the output of a worker to a file, and your program can have a terminal or a pipe. Your program can also have files in `__pycache__` that a worker does not have. If this changes the import, for example with another file or another constant, the proof says nothing about it. This is also true for an import that is random or depends on the time, for example on the order of a set of strings. Write each `import` of a project in a way that always does the same.
- Python does not report each change that an import can make. It does not report what a function in C does by itself, for example a database or a package with native code. It also does not report the work of a second interpreter in the same process, a change in another service, or a new file that `os.mknod` or `os.mkfifo` makes outside of the project. And py-fv does not compare the time of the last access: each `import` and each list of a folder can change it, also in py-fv itself. So do not use this time in an import. In a proof, production code cannot change in such a way what a model means, because the models come first. This is also true for the old model. But three other ways stay possible. The import of a model, also of an old one, can change what a later module means. One production module can change what another one means. And for a case with only generated tests, the import of the code comes before the first run of the model. Then the result is perhaps about the state after the change.
- Only the first worker describes the files for the comparison with the base version.
- The Python function `prove` has no other process, because its caller has already imported the program. In CI, use the command.

### 5.4 Only a replay and a generated test run a function

The option [`--replay`](REPLAY.md) runs the code and the model with the exact input of a failed goal. [Generated tests](TESTS.md) run them with many inputs, but only for a case that requires them. No other part of py-fv calls a function of the project. Both use the same processes:

```
checker ─▶ worker: describes the model ─▶ parameters and hashes
   │
   ├─▶ trial: the model ─▶ outcome ─┐
   ├─▶ trial: the code  ─▶ outcome ─┼─▶ the checker compares, two times
   └─▶ ...                          ┘
```

- **The checker** reads the input, compares its hash with the present model, and checks each argument. It accepts only a report that py-fv can write: the file has the form of the published schema, and each derived part is correct. A report about the present program must have exactly the goals of its translation, and each input must break its goal. No exact input of all files can break a proved goal. A hash says what a file is about, and not the name of its case, because two cases can have the same functions. So two files with the same hash must agree with each other. z3 calculates this in a process of its own, because it can stop its process if the memory is not enough. Only then the checker starts a function.
- **A trial** is a new process for one function. In a replay, it calls the function one time. In a [generated test](TESTS.md), it calls the function one time for each input. It compiles the source again, compares the hashes of its files, limits its own resources, calls the function, and writes the outcome as its last step. It gives no outcome if the other function of the case starts too. In the second trial of a function, this check starts after all imports, because a module can call its own function there. An outcome is data: the exact type and value, or the class of the error. A dataclass must be exactly the one in its source file, because the checker can only compare its name. Its module must also have this class before the call, because a function can load a module two times. The second trial of a function also imports the other modules of the case, in the order of the proof. A change by another module then gives another outcome. A function can also depend on the modules that py-fv loads for its own work. So `plain.py` calls the function, and it only uses modules that Python always loads. In the first trial, it is exactly the Python that started py-fv. It loads py-fv after the last call, and then `trial.py` checks what happened. In the second trial, it has the settings of py-fv, and it loads py-fv before the project.
- **The checker compares** the outcomes of two complete runs. It accepts only a complete answer of the correct trial.

A replay can never improve a verdict. It confirms a failed goal, or shows a contradiction: if the program is the same and Python shows no difference, then py-fv itself, a solver or the environment has an error.

## 6. When the code changes

- **The code changes, the policy does not.** The proof runs again. A correct refactor passes with no extra work.
- **The policy changes.** The model and the code both change. Reviewers read the model change.
- **Protection of the model.** `pyfv PROJECT --base REF` compares the specification of each case with the base version. The [CI guide](CI.md) explains the setup.

The specification is the registration and every file of the git repository that py-fv reads for the model and the rules. This includes files outside the project folder. A file must belong to the compared version or to an installed package. If it does not, the check stops. Shared types belong to it: a pull request that limits `Cents` to zero would make almost every proof pass.

The text of a file does not give its complete meaning. The meaning of `from ..prices import rate` also depends on the package of the module, and one file can be in two packages through links. So py-fv compares the package too. It also compares the path and the content of each installed file that the model uses. The code of the project can choose between two copies of a package, for example with `sys.path`.

There are two situations:

1. **The specification is the same.** Then the normal check has already proved the new code against the base model.
2. **The specification is different.** Then a person must approve it, and the exit code is 3. For the reviewer, the checker also checks the new code with the old files of the specification, and shows any difference.

A changed specification always needs approval, even if the new code agrees with the old specification. The reason is that this second proof can use the old types and helpers in the new code. Then it is not a proof about the exact new code, and the message names these files. If the old specification contains the file of the code itself, the checker makes no statement. It would compare the old code. The copy for this second proof has the links of the new version, and it checks the case that the base version registers. So the second proof can be impossible, for example if an old link led to the old specification, or if an old file is a folder now. The message says this.

Section 5.1 explains why this list of files is complete. A program can change where Python searches for a module. So a worker imports the models of each version (section 5.3), and it does the same work for both. The base version is a real checkout, made with `git worktree`. It is the version in which the work on the branch started. If git finds more than one such version, or if the clone does not have the complete history, the check stops. So the checker also notices a new file that hides an old one, a link to another folder, a changed submodule, and a change of `sys.path`.

The checker cannot see one thing: git does not contain the environment of the CI job. Both versions run with the present environment, for example with the same `PYTHONPATH`. The [CI guide](CI.md) explains this limit.

If the models of the base version do not run, their meaning is not known. Then a person must approve the change.

The code and the model must be independent:

- An error stops the check if the model or a rule uses the production function, or if the production function uses the model. The proof is then trivial. py-fv compares the files and not only the names of the modules, because one file can have two module names.
- A model that uses only the file of the production function is reported.
- The code and the model can call the same helper function. The proof says nothing about this helper, so the output names it.

A case can move to another project of the same repository. Then it looks new there. So the checker also compares the registrations of all other projects with the base version.

### 6.1 Concurrency

A function model cannot describe interleavings. For these, a person writes a TLA+ specification of the system. The state transitions in it are not written by hand:

```
models/job.py: step ─▶ z3 terms ─┬─▶ goals: jobs/machine.py gives the same result
                                 └─▶ TLA+ operator Step ─▶ TLC with specs/JobQueue.tla
```

So the production code equals the model, and TLC examines the same model in the system. Both paths use the same translation. A test compares the generated operators with real Python.

A run without errors is not enough for the verdict `CHECKED`. py-fv also requires all of these:

- The `.cfg` file has an invariant or a property.
- py-fv can read the complete `.cfg` file. It accepts sections with names, `Name = value`, `Name <- Operator` and `\*` comments.
- Each input of a generated operator is valid for its Python type. For any other input, the operator has no value, and TLC stops with an error.
- The checked formulas use every generated operator. py-fv follows the definitions from the names in the `.cfg` file. It uses the parsed specification from SANY, the parser of TLC. Each `INSTANCE` of a module has its own values for the constants of this module, so py-fv follows each instance separately. An argument counts only if the called operator uses it. The specification must load the module with `EXTENDS`. py-fv does not prove that TLC reaches each use.
- TLC looks at all states. The `.cfg` file has no `CONSTRAINT`, `ACTION_CONSTRAINT`, `SYMMETRY` or `VIEW`, because an error can stay in a state that TLC then leaves out. Write a limit in the specification, for example in the next-state action. Then it is a visible part of the system.
- The `.cfg` file gives values only to a declared `CONSTANT`. TLC can also replace a definition, for example an invariant or `Nat`.
- In `Name <- Operator`, the specification contains the operator, and its value cannot change between states. No module of TLC has another operator with this name, because TLC would use that one.
- A text in the `.cfg` file has no `\`. TLC reads such a text in another way than in the specification.
- Each `INVARIANT` depends on the state, and each `PROPERTY` is a temporal formula. Without this, TLC checks only the first state, or nothing.
- TLC gives no warning. For example, it warns if the subscript of `[][Next]_vars` does not contain all variables. TLA+ then permits steps that TLC does not look at.
- Each PlusCal algorithm has its present translation. TLC reads only the translation. It compares a checksum, but not for a module that is used with `INSTANCE`, and not for the word `fair`. So py-fv translates a copy again, and compares the two. The options of the translation must be in the file, for example `PlusCal options (-termination)`.
- The checked formulas use only operators of TLC that always have the same meaning. For example, `TLCGet`, `TLCSet` and `RandomElement` can stop the search or make it random.
- No file has the name of a standard module, such as `Integers.tla`. TLC uses its own program for these names.
- TLC finds at least one state.

TLC gets exactly the words that py-fv read from the `.cfg` file, without the comments. So both see the same settings.

With `CHECK_DEADLOCK FALSE`, the output says `without a deadlock check`.

Five gaps stay open:

1. TLC examines a fixed size, for example three workers. This is not a proof for all sizes.
2. Nobody proves that the database and the SQL behave as the specification says.
3. TLC remembers a state as a number with 64 bits. Two states can have the same number, and TLC then looks at only one of them. This is very improbable for a small system.
4. If `CHOOSE` or `CASE` has more than one possible value, TLA+ does not say which one it is. TLC always takes the same one, and does not look at the others.
5. TLC does not check an `ASSUME` of a module that is used only with `INSTANCE`.

## 7. What happens to unit tests

A proof makes example tests of the same calculation unnecessary. These tests stay useful:

- A few readable examples of the **model**, so that reviewers can check policy numbers such as 5% or 30 days.
- Tests of everything outside the function: callers, databases, external APIs.
- Tests of the checker itself (section 8).

## 8. What a proof relies on

1. **The model** expresses what the business wants. Only people can check this.
2. **The translation** from Python to z3 is correct. It is tested, not proved. The test suite runs the translated function and the real function on random inputs and compares the results. It also writes 500 random programs, and checks that each program with the verdict "proved" gives the same result as its model in Python. Version 0.1.0 accepted some incorrect programs. `tests/test_soundness.py` contains each known case.
3. **The solvers** do not both make the same mistake. A single wrong "proved" from z3 or cvc5 cannot pass a goal. The two solvers do share the translation in point 2, so they cannot find a mistake there. This is the largest risk.
4. **The interpreter** follows the Python language reference for the subset. Production does not need CPython, but py-fv itself needs it, because it compares the source with the bytecode. Numba and C-typed Cython are not covered, because their integers can overflow.
5. **Callers respect the types.** Python does not check `Annotated` limits at run time. Validate data at the system boundary, for example with Pydantic. Each value must have exactly the type of its annotation, and not a subclass of it. For example, a subclass of `int` can have its own `+`. py-fv finds a subclass of a dataclass only if the program loads its module.
6. **Python runs the `assert` lines.** The options `-O` and `-OO` remove them. py-fv rejects a dataclass with an `assert` if it runs with such an option itself. It cannot see how production runs. If production uses `-O`, validate the same rules in the callers, also if CI runs without it.
7. **Nothing replaces functions at run time**, such as monkeypatching.

The checker imports the modules that it checks, so their top-level code runs. With `--base`, this includes the models of the base version. Do not use it on untrusted code.

## 9. Decisions

| ID | Decision | Reason |
| --- | --- | --- |
| D1 | A separate full model replaces contracts in the code. | Contracts such as `ensure` protect only the rules that somebody writes. A change of the VIP discount from 5% to 50% broke no such rule in the checkout example. |
| D2 | No decorators, `ensure` or `invariant` in production code. | They add repetition and make the code harder to read. |
| D3 | The model is written in Python. | Reviewers and developers already know it. The same translation reads both files. |
| D4 | No `float` or `Decimal`. | Both round. Integer cents are exact. |
| D5 | No separate intermediate representation (IR) yet. | Translating directly to z3 terms is simpler, and both solvers read the SMT-LIB export. A prover that is not an SMT solver, such as Lean, will need an IR. |
| D6 | Python is not generated from the model. | The production code stays free to differ in structure and speed. |
| D7 | z3 and cvc5 must both prove each goal. | A solver is a large program and can have errors. Two independent solvers make a wrong proof much less likely. The cost is about 3 seconds instead of 1 for the examples. |
| D8 | TLA+ operators are generated from the Python models for each run. | A state machine that people write two times can become different. A generated file in the repository can become outdated. |
| D9 | TLC runs only with `--tla`. | TLC needs Java. Without the option, the output says `NOT CHECKED`. |
| D10 | py-fv compares the source of each function with the code that Python compiled. | A proof about source text is worthless if Python runs something else. |
| D11 | The process that imports the project only translates. | Code of the project could otherwise change the verdict or its output. The cost is two more starts of Python for each run, and one more for each module of a case. These run at the same time. |
| D12 | The text and the JSON report come from the same objects. | Nobody has to read a verdict from printed text. Text of the project could look like a verdict. |
| D13 | The decision about a merge is a [pure function](GATE.md), separate from the checks. | Its rules can then be tested without a project or a solver. An approval is a fact for the decision, and never changes a result. |
| D14 | An exact input is separate from the text for a person, and py-fv calculates the goal again with it. | A program must never read a printed value as code. The source of a value is then not important: z3 gives no value for a parameter that does not change the failure. |
| D15 | A replay needs its own option and the name of the case. | A proof runs no code of the project, and this must stay true. |
| D16 | A saved input belongs to a hash of the model. | An input for another model says nothing. A person must decide about it, so py-fv stops and never ignores it. |
| D17 | Generated tests have their own generator, and they do not use the translation. | Then an error in the translation cannot hide a difference. The generator is small, needs no other package, and gives the same inputs in each version of Python. |
| D18 | A case says which methods it needs, and py-fv never changes a method. | A failed proof with 1000 equal samples is still a failed proof. If a project wants a weaker check, its registration must say it, and a person reviews this change. |
| D19 | For a model without a proof, py-fv compares all files that it imports. If its text uses something outside these files and a fixed list of Python modules, a person must always look at it. | The proof knows the meaning of each line, and a test does not. An additional review is better than a wrong `MODEL UNCHANGED`. A run shows only some of the ways to use a file, and it depends on the inputs, their order and the folder. A text does not. |

D1 to D3 replace the design of draft v0.2, which used annotations in the code and specs in the language of each prover.

## 10. Status and next steps

The prototype covers sections 3 to 6 with z3 and cvc5. It proves the checkout and job examples and rejects the wrong edits in `tests/test_edits.py` and `tests/test_jobs.py`. It also checks the job queue with TLA+. A case can require [generated tests](TESTS.md) for code that the proof does not support.

| Step | Content | Why |
| --- | --- | --- |
| 1 | Translation tests as a command for the user's own cases | Section 8, point 2 should hold for every project, not only for the examples. |
| 2 | A general subset: methods, `str`, `None`, sequences, exceptions, all loops | Real code needs it. This step has its own design. |
| 3 | IR and a Lean 4 backend | For goals that the solvers leave open, such as harder nonlinear arithmetic. |

Open questions:

1. How should the checker match loops with a different structure, for example two production loops against one model loop?
2. How do we report a refuted loop goal when no real input reaches it?

The approach of proving code against a reviewed statement on each build follows Anthropic's [Rattle](https://github.com/anthropics/rattle). Rattle proves programs down to the executable. py-fv stops at the Python source.
