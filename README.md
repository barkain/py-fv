# py-fv

Prove that ordinary Python code gives the same result as a simple, reviewed model, for every valid input.

You write the business logic once as a clear **model**. The production **code** can be messy, fast, or change every week. On each change, the checker proves that both still agree. The production code needs type hints, but no decorators, contracts or build step.

> **Status:** early prototype. It supports a small subset of Python and is not ready for production use.

## Try it

You need [uv](https://docs.astral.sh/uv/) and Python 3.12 or later.

```bash
uv sync
```

```bash
uv run pyfv examples
```

```
checkout: PROVED (54/54 goals)
billing: PROVED (3/3 goals)
```

Now change `* 5 // 100` to `* 50 // 100` in [`examples/shop/checkout.py`](examples/shop/checkout.py) and run it again. The checker refutes the change and prints values that show the difference.

## Add your own case

1. Write the model as plain functions, one per business rule. See [`examples/models/checkout.py`](examples/models/checkout.py).
2. Register the code and the model in your `pyproject.toml`:

   ```toml
   [tool.pyfv.cases.checkout]
   code = "shop.checkout:checkout"
   model = "models.checkout:bill"
   rules = "models.checkout:rules"   # optional facts about every result
   ```

3. Run `pyfv PROJECT` in CI. The exit code is 0 only if every goal is proved.

The [design document](docs/DESIGN.md) explains the proof method, the supported subset, and what a proof relies on.

## Development

```bash
uv run pytest
```

```bash
uv run ruff check . && uv run mypy src tests examples/shop examples/models
```
