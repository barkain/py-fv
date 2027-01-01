# py-fv

py-fv proves that a Python function gives the correct result for **all valid inputs**.

You write the business logic two times:

- The **model** is short and clear. People review it. It does not run in production.
- The **code** is your production function. It can be complex, and it can change frequently.

py-fv proves that the model and the code always give the same result. If they do not, py-fv shows you values that cause a difference.

> **Status:** This is an early prototype. It supports a small part of Python. Do not use it as the only check for production code.

## Example

The model gives the rule: the customer pays the remaining amount, and never less than zero.

```python
# models/billing.py
def additional_charge(price: Cents, paid: Cents) -> Cents:
    return max(price - paid, 0)
```

A developer changes the code and makes an error:

```python
# shop/billing.py
def additional_charge(price: Cents, paid: Cents) -> Cents:
    return price if paid < price else 0
```

py-fv finds the error:

```
billing: FAILED (2/3 goals)
  refuted: result equals the model (z3: refuted, cvc5: refuted)
    paid=1, price=2
```

The price is 2 and the customer paid 1. The code charges 2, but the correct charge is 1.

The code has type hints only. It has no decorators, and there is no build step.

## When to run it

py-fv is a check, such as a linter or a type checker. It does not run in production.

| When | How | If there is an error |
| --- | --- | --- |
| During development | You run `pyfv`. | You see the failure immediately. |
| In a pull request | CI runs `pyfv` with `--base`. | The CI job fails. |
| After a merge (optional) | CI runs `pyfv` without `--base`. | The CI job fails. |

In CI, this is the command:

```yaml
- run: uv run pyfv . --base HEAD^1
```

The [CI guide](docs/CI.md) shows this example from the pull request to the correction.

## How it works

py-fv does these steps for each function:

1. It reads the Python source of the code and the model. It does not run the functions.
2. It translates them to math. Each parameter becomes a symbol for all values of its type.
3. It makes **goals**. A goal is a statement that must be true for all inputs.
4. It sends each goal to two solvers, z3 and cvc5.

### The goal

For the billing example, the main goal is:

```math
\forall\, price, paid \in \mathbb{Z}:\quad
price \ge 0 \,\land\, paid \ge 0
\;\Rightarrow\;
code(price, paid) = model(price, paid)
```

The conditions `price ≥ 0` and `paid ≥ 0` come from the type `Cents`. Two other goals prove that the code and the model never return a negative amount.

### The math code

A solver cannot try all numbers, because there is no end to them. Thus py-fv asks the opposite question: **is there an input for which the code and the model are different?**

This is the question for the correct code. The language is [SMT-LIB](https://smt-lib.org/), the standard input language for these solvers. It is simplified to make it easier to read.

```smt2
(declare-const price Int)
(declare-const paid Int)

; the type Cents
(assert (>= price 0))
(assert (>= paid 0))

; code:  price - paid if paid < price else 0
(define-fun code () Int (ite (< paid price) (- price paid) 0))

; model: max(price - paid, 0)
(define-fun model () Int (ite (>= (- price paid) 0) (- price paid) 0))

; find values for which they are different
(assert (not (= code model)))
(check-sat) ; unsat
```

`ite` means "if, then, else". The answer `unsat` means that no such values exist. This is the proof: the code and the model are equal for all inputs.

For the incorrect code, only one line is different:

```smt2
(declare-const price Int)
(declare-const paid Int)
(assert (>= price 0))
(assert (>= paid 0))

; code:  price if paid < price else 0
(define-fun code () Int (ite (< paid price) price 0))
(define-fun model () Int (ite (>= (- price paid) 0) (- price paid) 0))

(assert (not (= code model)))
(check-sat) ; sat
```

The answer `sat` means that such values exist. The solver gives an example, such as `price=2` and `paid=1`. py-fv shows it to you.

### Loops

A cart can have any number of lines, so py-fv uses **induction**. Let $`c`$ and $`m`$ be the running totals of the code and the model. Let $`c'`$ and $`m'`$ be the totals after one more item.

The proof also needs an **invariant** $`I(m)`$: a fact about the totals that is true after each item. It comes from the types and the `assert` lines of the totals in the model. For the checkout, it is:

```math
I(m):\quad subtotal \ge 0 \;\land\; discount \ge 0 \;\land\; discount \le subtotal
```

py-fv proves these goals for all valid items and all other valid inputs:

| Goal | Statement |
| --- | --- |
| Before the loop | $`c_0 = m_0 \land I(m_0)`$ |
| Each item | $`c = m \land I(m) \Rightarrow c' = m' \land I(m')`$ |
| Result | $`c = m \land I(m) \Rightarrow result_{code}(c) = result_{model}(m)`$ |

If the three goals are true, the results are equal for carts of all lengths.

This method has two limits. They can cause a failure for correct code, but they cannot accept incorrect code:

- The code and the model must have the same running totals, with the same names.
- If the invariant is too weak, a solver can show totals that no real cart can have. Then add an `assert` to the type of the totals.

## Locks and concurrency

A proof about one function says nothing about several processes that run at the same time. For this, py-fv uses [TLA+](https://lamport.azurewebsites.net/tla/tla.html), a language for concurrent systems. Its model checker, TLC, examines every possible order of the steps.

1. Write the state machine as a pure function, for example `step(job, event)`. py-fv proves that the production code agrees with the model.
2. Write the system in TLA+: the processes, the database lock, the crashes and the time.
3. py-fv translates the Python model to a TLA+ operator. Thus you do not write the state machine again, and the two cannot become different.

```toml
[tool.pyfv.systems.job_queue]
spec = "specs/JobQueue.tla"
operators = { Step = "models.job:step", ValidJob = "jobs.domain:Job" }
```

You must have Java. Run the check with `--tla`:

```bash
uv run pyfv examples --tla
```

The result is `job_queue: CHECKED (all 4324 states)`. This is not the same as `PROVED`: TLC examines a system of a fixed size, for example three workers. The [example guide](examples/README.md#the-job-case) shows an error that only TLC can find.

> **Note:** At the first run, py-fv downloads a fixed version of the TLA+ tools from GitHub and checks its hash. To use your own copy, set `PYFV_TLA_TOOLS`.

## Install

You must have [uv](https://docs.astral.sh/uv/) and Python 3.12 or later.

1. Clone this repository.
2. Install the dependencies:

   ```bash
   uv sync
   ```

3. Check the examples:

   ```bash
   uv run pyfv examples
   ```

   The result is:

   ```
   checkout: PROVED (41/41 goals)
   billing: PROVED (3/3 goals)
   job: PROVED (70/70 goals)
   job_queue: NOT CHECKED (use --tla)
   coupon: TESTED (1000 generated inputs, this is not a proof)
   ```

The [example guide](examples/README.md) shows you how to change the code and read the results.

## Check your own function

1. Write the model in a separate file. Use one small function for each business rule.
2. Give the model and the code the same parameter names and the same types.
3. Add the function to `pyproject.toml`:

   ```toml
   [tool.pyfv.cases.billing]
   code = "shop.billing:additional_charge"
   model = "models.billing:additional_charge"
   ```

4. Run `pyfv` with the path of your project.

The exit code is 0 only if each required check succeeds. For this case, py-fv must prove all goals. Use this exit code to stop an incorrect change in CI.

### If the proof does not support the function

A case can require generated tests in place of a proof, or in addition to it:

```toml
[tool.pyfv.cases.coupon]
code = "shop.coupon:normalize"
model = "models.coupon:normalize"
require = ["test"]  # or ["prove", "test"]
```

py-fv then **runs** the code and the model with many inputs, and compares the results. The functions can use almost all of Python, but their parameters and results can be only `int`, `bool`, `str`, `Literal`, and these with `| None`. The result is `TESTED`, and never `PROVED`. The [test guide](docs/TESTS.md) describes the inputs and the limits.

Without `require`, a case needs a proof. py-fv never replaces a required proof with tests.

## Protect the model

A pull request can weaken the code and the model together. To find this, compare the model with the version on your main branch:

```bash
uv run pyfv examples --base origin/main
```

If the model, its rules, its types or its required methods are different, the exit code is 3. Then a person must review the change. The [CI guide](docs/CI.md) shows how to set this up in GitHub Actions.

## Results

| Result | Meaning | What to do |
| --- | --- | --- |
| `PROVED` | Both solvers proved all goals. | Continue. |
| `refuted` | A solver found values that cause a difference. | Correct the code or the model. |
| `open` | A solver did not give an answer in time. | Make the function simpler. |
| `conflict` | The two solvers do not agree. | Do not trust the result. One solver has an error. |
| `TESTED` | The code and the model gave the same results for all generated inputs. This is not a proof. | Continue. |
| `FAILED (generated tests)` | At least one input shows a problem, for example two different results. | Correct the code or the model. |
| `NOT TESTED` | A part of the tests did not run. The exit code is 2. | Read the reason. |
| `CHECKED` | TLC examined all states of a TLA+ system and found no error. | Continue. |
| `NOT CHECKED` (system) | You did not use `--tla`. | Use `--tla` in CI. |
| `NOT CHECKED` (case) | The model uses the code, or the code uses the model. So the proof is trivial. | Write both independently. |
| `NOT TRANSLATABLE` | The function uses Python that py-fv does not support. | Change the line in the message. |

If the code and the model call the same function, the result names it. The proof does not compare this function.

Exit code 0 means that each case has a success for each required method: `PROVED`, `TESTED` or both. With `--tla`, all systems must also be `CHECKED`. If py-fv checked nothing, the exit code is 2.

If the proof fails, py-fv can run both functions with the input that it found. This confirms the difference in real Python, and saves the input for later:

```bash
uv run pyfv examples --only billing --format json > report.json
uv run pyfv examples --only billing --replay report.json --save regressions
```

The [replay guide](docs/REPLAY.md) explains the results. A replay is never a proof.

The [pilot](pilot/README.md) shows how a program can use the proof and the replay to control a coding agent.

A program can read the same results as JSON with `--format json`. The [report guide](docs/REPORT.md) describes the format.

## Why you can trust a result

- **Two solvers.** [z3](https://github.com/Z3Prover/z3) and [cvc5](https://cvc5.github.io/) are different programs. py-fv accepts a goal only if both prove it.
- **Protected model.** The option `--base` finds each change to the model, its rules and its types.
- **No silent skip.** py-fv stops if it finds Python that it does not support.
- **Separate verdict.** Your project runs in processes of its own, which only translate. Another process runs the solvers and prints the results.
- **No calls.** A check imports your modules, but it never calls your functions. There are two exceptions: the option `--replay`, and a case that requires generated tests.
- **Tested translation.** The tests compare the translation with real Python on random inputs.

## What a proof does not include

- **An incorrect model.** py-fv proves that the code agrees with the model. People must review the model.
- **An error in the translation.** Both solvers use the same translation from Python. It is tested, but it is not proved.
- **Invalid inputs.** Python does not check limits such as `Cents` when it runs. Validate the data before you call the function.
- **Another import.** A module can do something else if your program loaded other modules before it, or if it has another environment. py-fv imports the project in different ways, also the code alone and the model alone, but not in each possible way.
- **Other code.** Databases, external services and callers are not in the proof. A TLA+ specification describes how a lock must work, but it does not test your SQL. Continue to test these parts.

> **Warning:** py-fv imports the modules that it checks. Do not use it on code that you do not trust.

## Supported Python

This list is for proofs. [Generated tests](docs/TESTS.md#limits) have other limits.

- **Types:** `int`, `bool`, `Literal` strings, enums, frozen dataclasses, integer limits with `Annotated`, and each of them as `X | None`.
- **Constants of a module:** numbers, `bool` values, texts, members of an enum and `None`, for example `LIMIT = 24 * 60`. Also the ones that a function imports.
- **Statements:** assignment, `if`, `return`, `continue`, and one `for` loop.
- **Operators:** `+`, `-`, `*`, comparisons, `min` and `max`. Also `//` and `%`, if the divisor is a positive constant.

This is a small part of Python. Most functions in real projects need more than this list.

Free `str` values, `float`, `Decimal`, `while`, `break`, methods, lists and dictionaries are not supported. The [design document](docs/DESIGN.md) gives the full list and explains the proof method.

## Development

Run the tests:

```bash
uv run pytest
```

Run the linter:

```bash
uv run ruff check .
```

Run the type checker:

```bash
uv run mypy src tests pilot examples/shop examples/models examples/jobs
```
