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
   checkout: PROVED (116/116 goals)
   billing: PROVED (3/3 goals)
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

The exit code is 0 only if py-fv proves all goals. Use this exit code to stop an incorrect change in CI.

## Protect the model

A pull request can weaken the code and the model together. To find this, compare the model with the version on your main branch:

```bash
uv run pyfv examples --base origin/main
```

If the model, its rules or its types are different, the exit code is 3. Then a person must review the change. The [CI guide](docs/CI.md) shows how to set this up in GitHub Actions.

## Results

| Result | Meaning | What to do |
| --- | --- | --- |
| `PROVED` | Both solvers proved all goals. | Continue. |
| `refuted` | A solver found values that cause a difference. | Correct the code or the model. |
| `open` | A solver did not give an answer in time. | Make the function simpler. |
| `conflict` | The two solvers do not agree. | Do not trust the result. One solver has an error. |
| `NOT TRANSLATABLE` | The function uses Python that py-fv does not support. | Change the line in the message. |

Only `PROVED` for all cases gives exit code 0.

## Why you can trust a result

- **Two solvers.** [z3](https://github.com/Z3Prover/z3) and [cvc5](https://cvc5.github.io/) are different programs. py-fv accepts a goal only if both prove it.
- **Protected model.** The option `--base` finds each change to the model, its rules and its types.
- **No silent skip.** py-fv stops if it finds Python that it does not support.
- **Tested translation.** The tests compare the translation with real Python on random inputs.

## What a proof does not include

- **An incorrect model.** py-fv proves that the code agrees with the model. People must review the model.
- **An error in the translation.** Both solvers use the same translation from Python. It is tested, but it is not proved.
- **Invalid inputs.** Python does not check limits such as `Cents` when it runs. Validate the data before you call the function.
- **Other code.** Databases, external services and callers are not in the proof. Continue to test them.

> **Warning:** py-fv imports the modules that it checks. Do not use it on code that you do not trust.

## Supported Python

- **Types:** `int`, `bool`, `Literal` strings, frozen dataclasses, and integer limits with `Annotated`.
- **Statements:** assignment, `if`, `return`, `continue`, and one `for` loop.
- **Operators:** `+`, `-`, `*`, comparisons, `min` and `max`. Also `//` and `%`, if the divisor is a positive constant.

`float`, `Decimal`, `while`, `break`, methods, lists and dictionaries are not supported. The [design document](docs/DESIGN.md) gives the full list and explains the proof method.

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
uv run mypy src tests examples/shop examples/models
```
